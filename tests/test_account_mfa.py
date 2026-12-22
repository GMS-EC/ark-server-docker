import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.core.database import db as shared_db
from app.core.mfa import totp_at
from app.core.rbac_manager import rbac_manager
from app.core.security import SESSION_COOKIE_NAME, _ip_security_tracker
from app.main import app


class TestAccountMfaAndSessions(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ark_e2_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / ".ark_state" / "arkmanager.db"
        self.secret_key = "test-e2-secret-key-2026"

        self._orig_db_path = shared_db.db_path
        self._orig_db_initialized = shared_db._initialized
        self._orig_db_secret = shared_db._secret_key_override

        shared_db.rebind(self.db_path, secret_key=self.secret_key)
        _ip_security_tracker.clear()

        self.owner_user = "owner_e2"
        self.owner_pass = "OwnerSecurePass!2026"
        rbac_manager.bootstrap_defaults(
            SimpleNamespace(panel_user=self.owner_user, panel_password=self.owner_pass)
        )
        self.client = TestClient(app)

    def tearDown(self) -> None:
        _ip_security_tracker.clear()
        shared_db.db_path = self._orig_db_path
        shared_db._initialized = self._orig_db_initialized
        shared_db._secret_key_override = self._orig_db_secret
        self._tmp.cleanup()

    def _login_password(self, client: TestClient, username: str, password: str):
        return client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )

    def test_profile_update_and_email_validation(self) -> None:
        res = self._login_password(self.client, self.owner_user, self.owner_pass)
        self.assertEqual(res.status_code, 302)

        bad = self.client.put(
            "/api/auth/me",
            json={"display_name": "Marcus", "email": "correo-invalido", "contact": "+593999"},
        )
        self.assertEqual(bad.status_code, 400)

        ok = self.client.put(
            "/api/auth/me",
            json={"display_name": "Marcus ARK", "email": "marcus@example.com", "contact": "discord#1234"},
        )
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["user"]["display_name"], "Marcus ARK")
        self.assertEqual(ok.json()["user"]["email"], "marcus@example.com")
        self.assertEqual(ok.json()["user"]["contact"], "discord#1234")

        me = self.client.get("/api/auth/me")
        self.assertEqual(me.status_code, 200)
        u = me.json()["user"]
        self.assertEqual(u["display_name"], "Marcus ARK")
        self.assertEqual(u["email"], "marcus@example.com")
        self.assertEqual(u["contact"], "discord#1234")
        self.assertFalse(u["totp_enabled"])
        self.assertNotIn("totp_secret_enc", u)
        self.assertNotIn("backup_codes_json", u)

    def test_totp_enroll_login_antireplay_backup_code_and_disable(self) -> None:
        res = self._login_password(self.client, self.owner_user, self.owner_pass)
        self.assertEqual(res.status_code, 302)

        # 1. Setup 2FA
        setup = self.client.post("/api/auth/2fa/setup")
        self.assertEqual(setup.status_code, 200)
        secret = setup.json()["secret"]
        self.assertTrue(len(secret) >= 16)
        self.assertIn("otpauth://totp/", setup.json()["otpauth_uri"])

        # 2. Confirmar con código inválido -> 400
        bad_confirm = self.client.post("/api/auth/2fa/confirm", json={"code": "000000"})
        self.assertEqual(bad_confirm.status_code, 400)

        # 3. Confirmar con código TOTP válido
        code_now = totp_at(secret)
        confirm = self.client.post("/api/auth/2fa/confirm", json={"code": code_now})
        self.assertEqual(confirm.status_code, 200)
        backup_codes = confirm.json()["backup_codes"]
        self.assertEqual(len(backup_codes), 8)

        # Verificar que el secreto TOTP en SQLite está cifrado con enc1$
        conn = sqlite3.connect(str(self.db_path))
        try:
            row = conn.execute(
                "SELECT totp_secret_enc, totp_enabled FROM users WHERE username = ?",
                (self.owner_user,),
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(int(row[1]), 1)
        self.assertTrue(str(row[0]).startswith("enc1$"))
        self.assertNotIn(secret, str(row[0]))

        # 4. Login desde cliente nuevo exige paso 2FA sin emitir cookie de sesión
        c2 = TestClient(app)
        login_step1 = self._login_password(c2, self.owner_user, self.owner_pass)
        self.assertEqual(login_step1.status_code, 200)
        self.assertIsNone(login_step1.cookies.get(SESSION_COOKIE_NAME))
        m = re.search(r'id="login-mfa-token" value="([^"]+)"', login_step1.text)
        self.assertIsNotNone(m, "Debe renderizar el token de desafío 2FA en login.html")
        mfa_token = m.group(1)

        # 5. Anti-replay: reutilizar el mismo código TOTP del mismo paso debe fallar (401)
        replay = c2.post("/api/auth/login/2fa", json={"mfa_token": mfa_token, "code": code_now})
        self.assertEqual(replay.status_code, 401)

        # 6. Usar un código de recuperación de un solo uso -> 200 y crea sesión
        use_bak = c2.post("/api/auth/login/2fa", json={"mfa_token": mfa_token, "code": backup_codes[0]})
        self.assertEqual(use_bak.status_code, 200)
        self.assertIsNotNone(use_bak.cookies.get(SESSION_COOKIE_NAME))
        self.assertEqual(c2.get("/api/auth/me").status_code, 200)

        # Verificar que quedan 7 códigos de recuperación
        st = self.client.get("/api/auth/2fa/status").json()
        self.assertTrue(st["totp_enabled"])
        self.assertEqual(st["backup_codes_remaining"], 7)

        # 7. Desactivar 2FA con contraseña incorrecta -> 401, con contraseña correcta -> 200
        bad_dis = self.client.post("/api/auth/2fa/disable", json={"password": "WrongPassword"})
        self.assertEqual(bad_dis.status_code, 401)

        ok_dis = self.client.post("/api/auth/2fa/disable", json={"password": self.owner_pass})
        self.assertEqual(ok_dis.status_code, 200)
        self.assertFalse(self.client.get("/api/auth/2fa/status").json()["totp_enabled"])

    def test_individual_session_revocation_and_revoke_others(self) -> None:
        c1 = TestClient(app)
        c2 = TestClient(app)
        c3 = TestClient(app)

        self.assertEqual(self._login_password(c1, self.owner_user, self.owner_pass).status_code, 302)
        self.assertEqual(self._login_password(c2, self.owner_user, self.owner_pass).status_code, 302)
        self.assertEqual(self._login_password(c3, self.owner_user, self.owner_pass).status_code, 302)

        sess_res = c1.get("/api/auth/sessions")
        self.assertEqual(sess_res.status_code, 200)
        sessions = sess_res.json()["sessions"]
        self.assertGreaterEqual(len(sessions), 3)
        current_sessions = [s for s in sessions if s["is_current"]]
        other_sessions = [s for s in sessions if not s["is_current"] and not s["revoked"]]
        self.assertEqual(len(current_sessions), 1)
        self.assertEqual(len(other_sessions), 2)

        # Revocar una sesión específica (una de las otras)
        target_sid = other_sessions[0]["id"]
        del_res = c1.delete(f"/api/auth/sessions/{target_sid}")
        self.assertEqual(del_res.status_code, 200)
        self.assertFalse(del_res.json()["was_current"])

        # c1 sigue autenticado, y entre c2 y c3 exactamente uno quedó revocado (401)
        self.assertEqual(c1.get("/api/auth/me").status_code, 200)
        statuses = sorted([c2.get("/api/auth/me").status_code, c3.get("/api/auth/me").status_code])
        self.assertEqual(statuses, [200, 401])

        # Revocar todas las demás sesiones desde c1
        rev_others = c1.post("/api/auth/sessions/revoke-others")
        self.assertEqual(rev_others.status_code, 200)
        self.assertGreaterEqual(rev_others.json()["revoked_count"], 1)

        # Ahora tanto c2 como c3 reciben 401, mientras c1 sigue activo
        self.assertEqual(c1.get("/api/auth/me").status_code, 200)
        self.assertEqual(c2.get("/api/auth/me").status_code, 401)
        self.assertEqual(c3.get("/api/auth/me").status_code, 401)

    def test_passkeys_crud_and_html_no_duplicate_ids(self) -> None:
        self.assertEqual(self._login_password(self.client, self.owner_user, self.owner_pass).status_code, 302)
        owner = shared_db.get_user_by_username(self.owner_user)
        pk = shared_db.add_user_passkey(
            int(owner["id"]),
            "cred-test-001",
            "cHVibGljLWtleS10ZXN0",
            0,
            "Bitwarden Test",
            ["internal"],
        )

        lst = self.client.get("/api/auth/passkeys")
        self.assertEqual(lst.status_code, 200)
        self.assertEqual(len(lst.json()["passkeys"]), 1)
        self.assertEqual(lst.json()["passkeys"][0]["name"], "Bitwarden Test")

        dl = self.client.delete(f"/api/auth/passkeys/{pk['id']}")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(len(self.client.get("/api/auth/passkeys").json()["passkeys"]), 0)

        # Verificar 0 IDs duplicados en / y 200 en /login
        dash = self.client.get("/")
        self.assertEqual(dash.status_code, 200)
        ids = re.findall(r'\bid="([^"]+)"', dash.text)
        dups = {i for i in ids if ids.count(i) > 1}
        self.assertEqual(dups, set(), f"IDs duplicados en HTML: {dups}")

        c_anon = TestClient(app)
        login_html = c_anon.get("/login")
        self.assertEqual(login_html.status_code, 200)
        self.assertIn("btn-login-passkey", login_html.text)


if __name__ == "__main__":
    unittest.main()
