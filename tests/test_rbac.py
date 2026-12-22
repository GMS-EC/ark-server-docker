import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.core.database import ArkDatabase, EXPECTED_TABLES, db as shared_db
from app.core.rbac_manager import (
    AntiLockoutError,
    PASSWORD_HASH_ALGO,
    PASSWORD_HASH_ITERATIONS,
    PERMISSION_CATALOG,
    RBACError,
    RBACManager,
    SYSTEM_ROLES,
    hash_password,
    sanitize_user,
    verify_password,
)
from app.core.security import (
    create_session_token,
    get_session_payload,
    revoke_session_token,
    revoke_user_sessions,
    verify_session_token,
)


class TestRBACFoundation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ark_rbac_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / ".ark_state" / "arkmanager.db"
        self.secret_key = "test-rbac-secret-key-e1a"

        # Save shared_db state so tests remain 100% isolated and never touch data/.ark_state/
        self._orig_db_path = shared_db.db_path
        self._orig_db_initialized = shared_db._initialized
        self._orig_db_secret = shared_db._secret_key_override

        self.db = ArkDatabase(db_path=self.db_path, secret_key=self.secret_key)
        self.rbac = RBACManager(db_instance=self.db)
        self.settings = SimpleNamespace(
            panel_user="owner_admin",
            panel_password="InitialOwnerPassword!2026",
        )

    def tearDown(self) -> None:
        shared_db.db_path = self._orig_db_path
        shared_db._initialized = self._orig_db_initialized
        shared_db._secret_key_override = self._orig_db_secret
        self._tmp.cleanup()

    def test_schema_has_11_tables_and_wal_mode(self) -> None:
        self.assertEqual(self.db.get_journal_mode(), "wal")
        self.assertEqual(self.db.check_integrity(), "ok")

        tables = set(self.db.list_tables())
        self.assertEqual(len(EXPECTED_TABLES), 14)
        for tbl in EXPECTED_TABLES:
            self.assertIn(tbl, tables, f"Tabla faltante en esquema SQLite: {tbl}")
        self.assertIn("roles", tables)
        self.assertIn("users", tables)
        self.assertIn("instance_members", tables)

    def test_pbkdf2_hashing_unique_salt_and_no_plaintext_in_sqlite(self) -> None:
        raw_pw = "SuperSecretArkPass!99"
        h1 = hash_password(raw_pw)
        h2 = hash_password(raw_pw)

        self.assertNotEqual(h1, h2, "Cada hash debe usar un salt aleatorio distinto")
        parts = h1.split("$")
        self.assertEqual(len(parts), 4)
        self.assertEqual(parts[0], PASSWORD_HASH_ALGO)
        self.assertEqual(int(parts[1]), PASSWORD_HASH_ITERATIONS)
        self.assertEqual(len(bytes.fromhex(parts[2])), 16)
        self.assertNotIn(raw_pw, h1)

        self.assertTrue(verify_password(raw_pw, h1))
        self.assertTrue(verify_password(raw_pw, h2))
        self.assertFalse(verify_password("WrongPassword!99", h1))
        self.assertFalse(verify_password("", h1))

        # Rechaza contraseñas menores a 8 caracteres
        with self.assertRaises(RBACError):
            hash_password("short7")

        # Verificar que en SQLite no queda texto plano
        self.rbac.bootstrap_defaults(self.settings)
        conn = sqlite3.connect(str(self.db_path))
        try:
            stored_hash = conn.execute(
                "SELECT password_hash FROM users WHERE username = 'owner_admin'"
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertTrue(str(stored_hash).startswith("pbkdf2_sha256$260000$"))
        self.assertNotIn(self.settings.panel_password, str(stored_hash))

    def test_bootstrap_idempotent_and_never_reverts_owner_password(self) -> None:
        res1 = self.rbac.bootstrap_defaults(self.settings)
        self.assertTrue(res1["owner_created"])
        self.assertEqual(set(res1["roles_created"]), set(SYSTEM_ROLES.keys()))
        self.assertEqual(len(self.rbac.list_roles()), len(SYSTEM_ROLES))
        self.assertEqual(len(self.rbac.list_users()), 1)

        # Autenticar con la contraseña inicial
        authed = self.rbac.authenticate_user("OWNER_ADMIN", self.settings.panel_password)
        self.assertIsNotNone(authed)
        assert authed is not None
        self.assertEqual(authed["username"], "owner_admin")
        self.assertTrue(authed["is_owner"])
        self.assertNotIn("password_hash", authed)
        self.assertTrue(bool(authed["last_login_at"]))

        # Cambiar contraseña del owner
        new_pw = "RotatedOwnerPass!2027"
        self.rbac.change_user_password(authed["id"], new_pw)

        # Volver a llamar bootstrap_defaults NO debe revertir la contraseña ni duplicar nada
        res2 = self.rbac.bootstrap_defaults(self.settings)
        self.assertFalse(res2["owner_created"])
        self.assertEqual(res2["roles_created"], [])
        self.assertEqual(len(self.rbac.list_users()), 1)
        self.assertIsNone(self.rbac.authenticate_user("owner_admin", self.settings.panel_password))
        self.assertIsNotNone(self.rbac.authenticate_user("owner_admin", new_pw))

    def test_custom_roles_crud_and_system_or_in_use_delete_protection(self) -> None:
        self.rbac.bootstrap_defaults(self.settings)

        # Crear rol personalizado
        role = self.rbac.create_role(
            name="Tribe Support",
            permissions=["console", "players", "logs"],
            description="Soporte para tribus",
        )
        self.assertEqual(role["id"], "tribe_support")
        self.assertFalse(role["is_system"])
        self.assertEqual(role["permissions"], ["console", "players", "logs"])

        # Actualizar permisos del rol personalizado
        updated = self.rbac.update_role(
            role["id"],
            permissions=["console", "players", "backups", "logs"],
            description="Soporte ampliado",
        )
        self.assertEqual(updated["permissions"], ["console", "players", "backups", "logs"])
        self.assertEqual(updated["description"], "Soporte ampliado")

        # Bloquear comodín '*' en roles personalizados
        with self.assertRaises(RBACError):
            self.rbac.create_role(name="Fake Owner", permissions=["*"])

        # Bloquear edición y borrado de roles del sistema
        for sys_id in SYSTEM_ROLES:
            with self.assertRaises(RBACError):
                self.rbac.update_role(sys_id, permissions=["logs"])
            with self.assertRaises(RBACError):
                self.rbac.delete_role(sys_id)

        # Asignar rol a un usuario -> bloquear borrado mientras esté en uso
        user = self.rbac.create_user(
            username="helper_one",
            password="HelperPassword!1",
            role_id=role["id"],
            instances=["main"],
        )
        with self.assertRaises(RBACError):
            self.rbac.delete_role(role["id"])

        # Al eliminar el usuario, el rol personalizado queda libre y se puede eliminar
        self.assertTrue(self.rbac.delete_user(user["id"]))
        self.assertTrue(self.rbac.delete_role(role["id"]))
        self.assertIsNone(self.rbac.get_role(role["id"]))

    def test_user_permissions_override_and_instance_scope_isolation(self) -> None:
        self.rbac.bootstrap_defaults(self.settings)

        # Usuario con rol 'operator' pero override de checkboxes únicamente en 'scorchednode'
        scoped_user = self.rbac.create_user(
            username="scorched.mod",
            password="ScorchedPass!2026",
            role_id="operator",
            instances=["scorchednode"],
            permissions_override=["console", "players"],
        )
        self.assertEqual(self.rbac.get_accessible_instances(scoped_user["id"]), ["scorchednode"])

        # En scorchednode: solo console y players (NO files ni power aunque el rol operator los tenga)
        self.assertEqual(
            self.rbac.get_effective_permissions(scoped_user["id"], "scorchednode"),
            {"console", "players"},
        )
        self.assertTrue(self.rbac.has_permission(scoped_user["id"], "console", "scorchednode"))
        self.assertTrue(self.rbac.has_permission(scoped_user["id"], "players", "scorchednode"))
        self.assertFalse(self.rbac.has_permission(scoped_user["id"], "power", "scorchednode"))
        self.assertFalse(self.rbac.has_permission(scoped_user["id"], "files", "scorchednode"))

        # En 'main' o 'ragnarok': sin membresía -> conjunto vacío
        self.assertEqual(self.rbac.get_effective_permissions(scoped_user["id"], "main"), set())
        self.assertFalse(self.rbac.has_permission(scoped_user["id"], "console", "main"))
        self.assertFalse(self.rbac.has_permission(scoped_user["id"], "players", "ragnarok"))

        # Usuario con alcance global '*' heredando del rol 'moderator'
        global_mod = self.rbac.create_user(
            username="global_mod",
            password="GlobalModPass!2026",
            role_id="moderator",
            instances="*",
        )
        self.assertEqual(self.rbac.get_accessible_instances(global_mod["id"]), ["*"])
        self.assertTrue(self.rbac.has_permission(global_mod["id"], "console", "main"))
        self.assertTrue(self.rbac.has_permission(global_mod["id"], "players", "scorchednode"))
        self.assertFalse(self.rbac.has_permission(global_mod["id"], "power", "scorchednode"))

        # Validación estricta de username e instance_id
        with self.assertRaises(RBACError):
            self.rbac.create_user("ab", "ValidPassword!1", "viewer")
        with self.assertRaises(RBACError):
            self.rbac.create_user("bad user!", "ValidPassword!1", "viewer")
        with self.assertRaises(RBACError):
            self.rbac.create_user("valid_user", "ValidPassword!1", "viewer", instances=["../../etc"])

    def test_anti_lockout_protects_last_active_owner(self) -> None:
        boot = self.rbac.bootstrap_defaults(self.settings)
        owner = boot["owner"]
        assert owner is not None

        # No se puede borrar, desactivar ni degradar al último owner activo
        with self.assertRaises(AntiLockoutError):
            self.rbac.delete_user(owner["id"])
        with self.assertRaises(AntiLockoutError):
            self.rbac.set_user_active(owner["id"], False)
        with self.assertRaises(AntiLockoutError):
            self.rbac.update_user(owner["id"], is_owner=False)
        with self.assertRaises(AntiLockoutError):
            self.rbac.update_user(owner["id"], role_id="admin")
        with self.assertRaises(AntiLockoutError):
            self.rbac.update_user(owner["id"], permissions_override=["console", "logs"])

        # Si existe un segundo owner activo, sí se permite desactivar o eliminar el primero
        second_owner = self.rbac.create_user(
            username="owner_two",
            password="SecondOwnerPass!2026",
            role_id="owner",
            is_owner=True,
        )
        deactivated = self.rbac.set_user_active(owner["id"], False)
        self.assertFalse(deactivated["is_active"])

        # Ahora second_owner es el último owner activo -> protegido nuevamente
        with self.assertRaises(AntiLockoutError):
            self.rbac.delete_user(second_owner["id"])
        with self.assertRaises(AntiLockoutError):
            self.rbac.set_user_active(second_owner["id"], False)

    def test_token_version_and_deactivation_invalidate_sessions_immediately(self) -> None:
        # Vincular shared_db al archivo temporal para probar security.py
        shared_db.rebind(self.db_path, secret_key=self.secret_key)
        rbac_shared = RBACManager()
        rbac_shared.bootstrap_defaults(self.settings)

        op = rbac_shared.create_user(
            username="op_session",
            password="OpSessionPass!2026",
            role_id="operator",
            instances=["main"],
        )
        tok1 = create_session_token(
            op["username"],
            user_id=op["id"],
            role=op["role_id"],
            token_version=op["token_version"],
        )
        self.assertEqual(verify_session_token(tok1), "op_session")
        payload1 = get_session_payload(tok1)
        self.assertIsNotNone(payload1)
        assert payload1 is not None
        self.assertEqual(payload1["uid"], op["id"])
        self.assertEqual(payload1["token_version"], 1)

        # Cambiar contraseña incrementa token_version -> tok1 queda rechazado de inmediato
        updated = rbac_shared.change_user_password(op["id"], "NewOpSessionPass!2027")
        self.assertEqual(updated["token_version"], 2)
        self.assertIsNone(verify_session_token(tok1))
        self.assertIsNone(get_session_payload(tok1))

        # Nuevo token con token_version=2 es válido
        tok2 = create_session_token(
            updated["username"],
            user_id=updated["id"],
            role=updated["role_id"],
            token_version=updated["token_version"],
        )
        self.assertEqual(verify_session_token(tok2), "op_session")

        # revoke_user_sessions() incrementa token_version -> tok2 queda rechazado
        new_tv = revoke_user_sessions(updated["id"])
        self.assertEqual(new_tv, 3)
        self.assertIsNone(verify_session_token(tok2))

        # Nuevo token con tv=3 funciona, luego desactivar usuario lo rechaza de inmediato
        tok3 = create_session_token(
            updated["username"],
            user_id=updated["id"],
            role=updated["role_id"],
            token_version=3,
        )
        self.assertEqual(verify_session_token(tok3), "op_session")
        rbac_shared.set_user_active(updated["id"], False)
        self.assertIsNone(verify_session_token(tok3))

        # Revocación explícita por revoked_tokens sobre token v2 de usuario activo
        owner = rbac_shared.get_user_by_username("owner_admin")
        assert owner is not None
        owner_tok = create_session_token(
            owner["username"],
            user_id=owner["id"],
            role=owner["role_id"],
            token_version=owner["token_version"],
        )
        self.assertEqual(verify_session_token(owner_tok), "owner_admin")
        self.assertTrue(revoke_session_token(owner_tok))
        self.assertIsNone(verify_session_token(owner_tok))

    def test_legacy_session_token_compatibility_when_db_has_no_users(self) -> None:
        # Caso 1: BD inicializada en ruta temporal sin usuarios sembrados
        empty_db_path = self.tmp_dir / ".ark_state" / "empty_users.db"
        shared_db.rebind(empty_db_path, secret_key=self.secret_key)
        self.assertEqual(shared_db.count_users(), 0)

        legacy_tok = create_session_token("admin")
        self.assertEqual(verify_session_token(legacy_tok), "admin")
        payload = get_session_payload(legacy_tok)
        self.assertIsNotNone(payload)
        assert payload is not None
        self.assertTrue(payload["legacy"])
        self.assertEqual(payload["username"], "admin")

        # Caso 2: BD inexistente en disco y no inicializada (no crea archivo)
        ghost_path = self.tmp_dir / "nonexistent_dir" / "ghost.db"
        shared_db.db_path = ghost_path
        shared_db._initialized = False
        self.assertEqual(verify_session_token(legacy_tok), "admin")
        self.assertFalse(ghost_path.exists())

    def test_sanitize_user_never_exposes_password_hash_and_catalog_complete(self) -> None:
        raw = {
            "id": 42,
            "username": "survivor",
            "password_hash": "pbkdf2_sha256$260000$abcd$ef01",
            "role_id": "viewer",
            "is_owner": False,
            "is_active": True,
        }
        cleaned = sanitize_user(raw)
        self.assertIsNotNone(cleaned)
        assert cleaned is not None
        self.assertNotIn("password_hash", cleaned)
        self.assertEqual(cleaned["username"], "survivor")
        self.assertIn("password_hash", raw, "sanitize_user no debe mutar el diccionario original")
        self.assertIsNone(sanitize_user(None))

        # Verificar catálogo de permisos completo
        catalog_keys = {item["key"] for item in PERMISSION_CATALOG}
        expected_keys = {
            "console",
            "power",
            "players",
            "files",
            "backups",
            "tasks",
            "mods",
            "settings",
            "logs",
            "cluster",
            "users.manage",
            "roles.manage",
            "system.backup",
        }
        self.assertEqual(catalog_keys, expected_keys)
        for item in PERMISSION_CATALOG:
            for field in ("key", "label", "group", "description"):
                self.assertTrue(bool(item.get(field)), f"Campo vacío {field} en {item}")


class TestRBACIntegrationHTTPWebSocket(unittest.TestCase):
    """Pruebas de integración E1b vía TestClient(app) completamente aisladas en TemporaryDirectory."""

    def setUp(self) -> None:
        from app.config import settings
        from app.core.cluster_manager import cluster_manager
        from app.core.file_manager import file_manager
        from app.core.security import _ip_security_tracker

        self._tmp = tempfile.TemporaryDirectory(prefix="ark_rbac_http_e1b_")
        self.tmp_dir = Path(self._tmp.name)
        self.state_dir = self.tmp_dir / ".ark_state"
        self.db_path = self.state_dir / "arkmanager.db"
        self.files_root = self.tmp_dir / "files_root"
        self.files_root.mkdir(parents=True, exist_ok=True)
        (self.files_root / "sample.txt").write_text("hola ark", encoding="utf-8")

        self._orig_state_dir = settings.state_dir
        self._orig_db_path = settings.db_path
        self._orig_admin_user = settings.admin_user
        self._orig_admin_password = settings.admin_password
        self._orig_base_dir = file_manager.base_dir
        self._orig_shared_db_path = shared_db.db_path
        self._orig_shared_db_init = shared_db._initialized
        self._orig_shared_db_secret = shared_db._secret_key_override
        self._orig_instances = dict(cluster_manager._instances)

        _ip_security_tracker.clear()

        settings.state_dir = self.state_dir
        settings.db_path = self.db_path
        settings.admin_user = "owner_e1b"
        settings.admin_password = "OwnerPass!E1b2026"
        file_manager.base_dir = self.files_root
        shared_db.rebind(self.db_path, secret_key=settings.secret_key)

    def tearDown(self) -> None:
        from app.config import settings
        from app.core.cluster_manager import cluster_manager
        from app.core.file_manager import file_manager
        from app.core.security import _ip_security_tracker

        _ip_security_tracker.clear()
        cluster_manager._instances = self._orig_instances
        file_manager.base_dir = self._orig_base_dir
        settings.state_dir = self._orig_state_dir
        settings.db_path = self._orig_db_path
        settings.admin_user = self._orig_admin_user
        settings.admin_password = self._orig_admin_password
        shared_db.db_path = self._orig_shared_db_path
        shared_db._initialized = self._orig_shared_db_init
        shared_db._secret_key_override = self._orig_shared_db_secret
        self._tmp.cleanup()

    def _login_cookie(self, client, username: str, password: str) -> str:
        from app.core.security import SESSION_COOKIE_NAME

        client.cookies.clear()
        resp = client.post(
            "/login",
            data={"username": username, "password": password},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302, f"Login fallido para {username}: {resp.status_code}")
        cookie_val = resp.cookies.get(SESSION_COOKIE_NAME)
        self.assertIsNotNone(cookie_val)
        assert cookie_val is not None
        client.cookies.clear()
        return cookie_val

    def _set_cookie(self, client, token: str) -> None:
        from app.core.security import SESSION_COOKIE_NAME

        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE_NAME, token)

    def test_lifespan_bootstrap_login_v2_auth_me_and_middleware_order(self) -> None:
        from fastapi.testclient import TestClient
        from app.main import InstanceContextMiddleware, RbacMiddleware, app
        from app.core.security import SESSION_COOKIE_NAME, SESSION_V2_PREFIX

        # Confirmar orden LIFO real: InstanceContextMiddleware debe quedar ANTES (más externo) que RbacMiddleware
        mw_classes = [m.cls for m in app.user_middleware]
        self.assertIn(InstanceContextMiddleware, mw_classes)
        self.assertIn(RbacMiddleware, mw_classes)
        self.assertLess(
            mw_classes.index(InstanceContextMiddleware),
            mw_classes.index(RbacMiddleware),
            "InstanceContextMiddleware debe ejecutarse ANTES que RbacMiddleware",
        )

        # Confirmar 0 rutas duplicadas en app.routes
        route_keys = []
        for r in app.routes:
            path = getattr(r, "path", None)
            methods = getattr(r, "methods", None)
            if path and methods:
                for m in sorted(methods):
                    if m in ("HEAD", "OPTIONS"):
                        continue
                    route_keys.append((m, path))
        self.assertEqual(len(route_keys), len(set(route_keys)), f"Rutas duplicadas detectadas: {route_keys}")

        with TestClient(app) as client:
            # Rutas sin auth -> 401 en /api/* y 302 -> /login en /
            self.assertEqual(client.get("/api/auth/me").status_code, 401)
            self.assertEqual(client.get("/api/permissions").status_code, 401)
            self.assertEqual(client.get("/api/roles").status_code, 401)
            self.assertEqual(client.get("/api/users").status_code, 401)
            self.assertEqual(client.get("/api/status").status_code, 401)
            r_home_unauth = client.get("/", follow_redirects=False)
            self.assertEqual(r_home_unauth.status_code, 302)
            self.assertEqual(r_home_unauth.headers.get("location"), "/login")

            # Login como owner inicial -> cookie v2.* con uid y tv
            owner_cookie = self._login_cookie(client, "owner_e1b", "OwnerPass!E1b2026")
            self.assertTrue(owner_cookie.startswith(SESSION_V2_PREFIX))
            payload = get_session_payload(owner_cookie)
            self.assertIsNotNone(payload)
            assert payload is not None
            self.assertIsNotNone(payload["uid"])
            self.assertEqual(payload["token_version"], 1)
            self.assertEqual(payload["role"], "owner")

            # GET / autenticado -> 200 OK
            self._set_cookie(client, owner_cookie)
            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)

            # GET /api/auth/me -> sanitizado, sin password_hash, con accessible_instances y effective_permissions
            r_me = client.get("/api/auth/me")
            self.assertEqual(r_me.status_code, 200)
            me = r_me.json()
            self.assertNotIn("password_hash", me["user"])
            self.assertEqual(me["user"]["username"], "owner_e1b")
            self.assertTrue(me["user"]["is_owner"])
            self.assertEqual(me["accessible_instances"], ["*"])
            self.assertEqual(me["effective_permissions"], ["*"])
            self.assertEqual(len(me["permission_catalog"]), len(PERMISSION_CATALOG))

            # GET /api/permissions
            r_perms = client.get("/api/permissions")
            self.assertEqual(r_perms.status_code, 200)
            self.assertEqual(r_perms.json()["count"], len(PERMISSION_CATALOG))

            # GET /api/roles -> 5 roles del sistema con user_count
            r_roles = client.get("/api/roles")
            self.assertEqual(r_roles.status_code, 200)
            roles_by_id = {r["id"]: r for r in r_roles.json()["roles"]}
            self.assertEqual(set(roles_by_id.keys()), set(SYSTEM_ROLES.keys()))
            self.assertEqual(roles_by_id["owner"]["user_count"], 1)

    def test_viewer_permissions_and_ws_1008(self) -> None:
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        from app.main import app

        with TestClient(app) as client:
            owner_cookie = self._login_cookie(client, "owner_e1b", "OwnerPass!E1b2026")
            self._set_cookie(client, owner_cookie)

            # Crear usuario viewer con alcance solo en 'main'
            r_create = client.post(
                "/api/users",
                json={
                    "username": "viewer_main",
                    "password": "ViewerPass!2026",
                    "display_name": "Viewer Main",
                    "role_id": "viewer",
                    "instances": ["main"],
                },
            )
            self.assertEqual(r_create.status_code, 200, r_create.text)
            self.assertNotIn("password_hash", r_create.json()["user"])

            viewer_cookie = self._login_cookie(client, "viewer_main", "ViewerPass!2026")
            self._set_cookie(client, viewer_cookie)

            # Permitidos para viewer (logs en main)
            self.assertEqual(client.get("/api/activity").status_code, 200)
            self.assertEqual(client.get("/api/diagnostics/latest").status_code, 200)
            self.assertEqual(client.get("/api/status").status_code, 200)

            # Denegados (403)
            self.assertEqual(client.delete("/api/activity").status_code, 403)
            self.assertEqual(client.post("/api/server/start").status_code, 403)
            self.assertEqual(client.get("/api/files/list").status_code, 403)
            self.assertEqual(client.get("/api/settings").status_code, 403)
            self.assertEqual(client.get("/api/users").status_code, 403)
            self.assertEqual(client.get("/api/system/db/backup").status_code, 403)
            self.assertEqual(client.get("/api/cluster/db/backup").status_code, 403)
            # Default-deny en ruta desconocida /api/*
            self.assertEqual(client.get("/api/nonexistent_secret_route").status_code, 403)

            # WebSocket /ws/console sin permiso console -> cierra con 1008
            with self.assertRaises(WebSocketDisconnect) as ws_ctx:
                with client.websocket_connect("/ws/console"):
                    pass
            self.assertEqual(ws_ctx.exception.code, 1008)

    def test_scoped_user_instance_isolation_cluster_filter_and_ws(self) -> None:
        from fastapi.testclient import TestClient
        from starlette.websockets import WebSocketDisconnect
        from app.main import app

        with TestClient(app) as client:
            owner_cookie = self._login_cookie(client, "owner_e1b", "OwnerPass!E1b2026")
            self._set_cookie(client, owner_cookie)

            # Persistir dos nodos en SQLite: main y scorchednode
            shared_db.upsert_instance(
                "main",
                {
                    "id": "main",
                    "name": "Principal (The Island)",
                    "map": "TheIsland",
                    "server_port": 7777,
                    "query_port": 27015,
                    "rcon_port": 27020,
                    "rcon_password": "secret_main_rcon",
                },
            )
            shared_db.upsert_instance(
                "scorchednode",
                {
                    "id": "scorchednode",
                    "name": "Scorched Node",
                    "map": "ScorchedEarth_P",
                    "server_port": 7787,
                    "query_port": 27025,
                    "rcon_port": 27030,
                    "rcon_password": "secret_scorched_rcon",
                },
            )
            from app.core.cluster_manager import cluster_manager
            cluster_manager._load_instances()

            # Crear usuario con permisos override ['files', 'console'] SOLO en 'scorchednode'
            r_create = client.post(
                "/api/users",
                json={
                    "username": "scorched_ops",
                    "password": "ScorchedOps!2026",
                    "display_name": "Scorched Ops",
                    "role_id": "viewer",
                    "instances": ["scorchednode"],
                    "permissions_override": ["files", "console"],
                },
            )
            self.assertEqual(r_create.status_code, 200, r_create.text)

            scoped_cookie = self._login_cookie(client, "scorched_ops", "ScorchedOps!2026")
            self._set_cookie(client, scoped_cookie)

            # GET / sigue devolviendo 200 aunque no tenga acceso a 'main'
            self.assertEqual(client.get("/").status_code, 200)

            # Con X-Ark-Instance: scorchednode -> 200 en files/list y server/commands
            self.assertEqual(
                client.get("/api/files/list", headers={"X-Ark-Instance": "scorchednode"}).status_code,
                200,
            )
            self.assertEqual(
                client.get("/api/server/commands", headers={"X-Ark-Instance": "scorchednode"}).status_code,
                200,
            )

            # Con X-Ark-Instance: main -> 403 en files/list, server/commands y status
            self.assertEqual(
                client.get("/api/files/list", headers={"X-Ark-Instance": "main"}).status_code,
                403,
            )
            self.assertEqual(
                client.get("/api/server/commands", headers={"X-Ark-Instance": "main"}).status_code,
                403,
            )
            self.assertEqual(
                client.get("/api/status", headers={"X-Ark-Instance": "main"}).status_code,
                403,
            )

            # GET /api/cluster/instances y /api/cluster/status solo listan scorchednode (sin contraseñas)
            r_inst = client.get("/api/cluster/instances")
            self.assertEqual(r_inst.status_code, 200)
            inst_list = r_inst.json()["instances"]
            self.assertEqual([i["id"] for i in inst_list], ["scorchednode"])
            self.assertNotIn("rcon_password", inst_list[0])

            r_cstatus = client.get("/api/cluster/status")
            self.assertEqual(r_cstatus.status_code, 200)
            self.assertEqual([i["id"] for i in r_cstatus.json()["instances"]], ["scorchednode"])

            # WS /ws/console?instance=main -> cierra 1008
            with self.assertRaises(WebSocketDisconnect) as ws_main_ctx:
                with client.websocket_connect("/ws/console?instance=main"):
                    pass
            self.assertEqual(ws_main_ctx.exception.code, 1008)

            # WS /ws/console?instance=scorchednode -> permite conectar
            with client.websocket_connect("/ws/console?instance=scorchednode") as ws:
                self.assertIsNotNone(ws)

    def test_anti_escalation_and_session_invalidation_on_password_or_revoke(self) -> None:
        from fastapi.testclient import TestClient
        from app.main import app

        with TestClient(app) as client:
            owner_cookie = self._login_cookie(client, "owner_e1b", "OwnerPass!E1b2026")
            self._set_cookie(client, owner_cookie)
            owner_me = client.get("/api/auth/me").json()
            owner_id = owner_me["user"]["id"]

            # Crear usuario 'admin' (tiene users.manage y roles.manage, NO system.backup ni is_owner)
            r_adm = client.post(
                "/api/users",
                json={
                    "username": "panel_admin",
                    "password": "PanelAdmin!2026",
                    "display_name": "Panel Admin",
                    "role_id": "admin",
                    "instances": "*",
                },
            )
            self.assertEqual(r_adm.status_code, 200, r_adm.text)
            admin_cookie = self._login_cookie(client, "panel_admin", "PanelAdmin!2026")
            self._set_cookie(client, admin_cookie)

            # Admin puede listar usuarios y roles
            self.assertEqual(client.get("/api/users").status_code, 200)
            self.assertEqual(client.get("/api/roles").status_code, 200)

            # Anti-escalada 1: conceder system.backup en rol o usuario -> 403
            self.assertEqual(
                client.post(
                    "/api/roles",
                    json={"name": "Sneaky Backup", "permissions": ["logs", "system.backup"]},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/users",
                    json={
                        "username": "sneaky_user",
                        "password": "SneakyPass!2026",
                        "role_id": "viewer",
                        "instances": ["main"],
                        "permissions_override": ["logs", "system.backup"],
                    },
                ).status_code,
                403,
            )

            # Anti-escalada 2: conceder '*' -> 403
            self.assertEqual(
                client.post(
                    "/api/roles",
                    json={"name": "Wildcard Role", "permissions": ["*"]},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/users",
                    json={
                        "username": "wild_user",
                        "password": "WildPass!2026",
                        "role_id": "viewer",
                        "instances": ["main"],
                        "permissions_override": ["*"],
                    },
                ).status_code,
                403,
            )

            # Anti-escalada 3: asignar rol 'owner' o marcar is_owner=True -> 403
            self.assertEqual(
                client.post(
                    "/api/users",
                    json={
                        "username": "fake_owner",
                        "password": "FakeOwner!2026",
                        "role_id": "owner",
                        "instances": "*",
                    },
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    "/api/users",
                    json={
                        "username": "fake_owner2",
                        "password": "FakeOwner2!2026",
                        "role_id": "admin",
                        "is_owner": True,
                        "instances": "*",
                    },
                ).status_code,
                403,
            )

            # Anti-escalada 4: editar, cambiar contraseña, revocar sesiones o borrar al owner -> 403
            self.assertEqual(
                client.put(
                    f"/api/users/{owner_id}",
                    json={"display_name": "Hacked Owner"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(
                    f"/api/users/{owner_id}/password",
                    json={"new_password": "HackedOwnerPass!2026"},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.post(f"/api/users/{owner_id}/revoke-sessions").status_code,
                403,
            )
            self.assertEqual(
                client.delete(f"/api/users/{owner_id}").status_code,
                403,
            )

            # Anti-escalada 5: editar o borrar un rol del sistema -> 403
            self.assertEqual(
                client.put(
                    "/api/roles/viewer",
                    json={"permissions": ["logs", "console"]},
                ).status_code,
                403,
            )
            self.assertEqual(
                client.delete("/api/roles/viewer").status_code,
                403,
            )

            # CRUD legítimo de rol personalizado + borrado bloqueado si tiene usuario asignado
            r_custom = client.post(
                "/api/roles",
                json={"name": "Tribe Helper", "permissions": ["console", "players", "logs"]},
            )
            self.assertEqual(r_custom.status_code, 200, r_custom.text)
            custom_role_id = r_custom.json()["role"]["id"]

            r_helper = client.post(
                "/api/users",
                json={
                    "username": "helper_user",
                    "password": "HelperPass!2026",
                    "role_id": custom_role_id,
                    "instances": ["main"],
                },
            )
            self.assertEqual(r_helper.status_code, 200, r_helper.text)
            helper_id = r_helper.json()["user"]["id"]

            # No se puede borrar rol en uso -> 409
            self.assertEqual(
                client.delete(f"/api/roles/{custom_role_id}").status_code,
                409,
            )

            # Cambio de contraseña propio (verificando current_password) invalida cookie v2 anterior -> 401
            helper_cookie_1 = self._login_cookie(client, "helper_user", "HelperPass!2026")
            self._set_cookie(client, helper_cookie_1)
            self.assertEqual(client.get("/api/auth/me").status_code, 200)
            # Contraseña actual incorrecta -> 400
            self.assertEqual(
                client.post(
                    f"/api/users/{helper_id}/password",
                    json={"current_password": "WrongPassword!", "new_password": "NewHelperPass!2027"},
                ).status_code,
                400,
            )
            # Contraseña actual correcta -> 200 e invalidación inmediata de helper_cookie_1
            r_pw = client.post(
                f"/api/users/{helper_id}/password",
                json={"current_password": "HelperPass!2026", "new_password": "NewHelperPass!2027"},
            )
            self.assertEqual(r_pw.status_code, 200, r_pw.text)
            self.assertEqual(client.get("/api/auth/me").status_code, 401)

            # Nuevo login + revoke-sessions invalida inmediatamente la nueva cookie -> 401
            helper_cookie_2 = self._login_cookie(client, "helper_user", "NewHelperPass!2027")
            self._set_cookie(client, helper_cookie_2)
            self.assertEqual(client.get("/api/auth/me").status_code, 200)

            self._set_cookie(client, admin_cookie)
            r_rev = client.post(f"/api/users/{helper_id}/revoke-sessions")
            self.assertEqual(r_rev.status_code, 200, r_rev.text)

            self._set_cookie(client, helper_cookie_2)
            self.assertEqual(client.get("/api/auth/me").status_code, 401)

            # Borrar usuario y luego borrar el rol personalizado libre -> 200
            self._set_cookie(client, admin_cookie)
            self.assertEqual(client.delete(f"/api/users/{helper_id}").status_code, 200)
            self.assertEqual(client.delete(f"/api/roles/{custom_role_id}").status_code, 200)


if __name__ == "__main__":
    unittest.main()
