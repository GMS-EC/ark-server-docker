import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.core.database import (
    ArkDatabase,
    ENC_PREFIX,
    EXPECTED_TABLES,
    MIGRATION_FLAG_KEY,
    decrypt_secret,
    encrypt_secret,
)


class TestDatabaseSQLite(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ark_db_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / ".ark_state" / "arkmanager.db"
        self.secret_key = "test-super-secret-key-for-ark-b1"
        self.db = ArkDatabase(db_path=self.db_path, secret_key=self.secret_key)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_wal_mode_and_schema_tables(self) -> None:
        self.assertEqual(self.db.get_journal_mode(), "wal")
        self.assertEqual(self.db.check_integrity(), "ok")

        tables = set(self.db.list_tables())
        for expected in EXPECTED_TABLES:
            self.assertIn(expected, tables, f"Missing expected table: {expected}")

    def test_kv_meta_and_secret_encryption(self) -> None:
        self.db.set_meta("panel_version", "2.1.0")
        self.assertEqual(self.db.get_meta("panel_version"), "2.1.0")
        self.assertTrue(self.db.delete_meta("panel_version"))
        self.assertIsNone(self.db.get_meta("panel_version"))

        self.db.set_meta_json("runtime_sample", {"world": "TheIsland", "max_players": 20})
        self.assertEqual(self.db.get_meta_json("runtime_sample")["world"], "TheIsland")

        # Secret storage via enc1$
        secret_val = "https://discord.com/api/webhooks/123456/super-secret-token"
        self.db.set_meta_secret("discord_webhook", secret_val)

        raw_in_db = self.db.get_meta("discord_webhook")
        self.assertIsNotNone(raw_in_db)
        assert raw_in_db is not None
        self.assertTrue(raw_in_db.startswith(ENC_PREFIX))
        self.assertNotIn("super-secret-token", raw_in_db)
        self.assertNotIn("discord.com", raw_in_db)

        # Decrypts back to exact value
        self.assertEqual(self.db.get_meta_secret("discord_webhook"), secret_val)

    def test_enc1_idempotency_and_wrong_key_protection(self) -> None:
        plain = "rcon-admin-password-999"
        encrypted = encrypt_secret(plain, secret_key=self.secret_key)
        self.assertTrue(encrypted.startswith(ENC_PREFIX))
        self.assertNotIn(plain, encrypted)

        # Idempotent: encrypting an already encrypted enc1$ value does not double-encrypt
        encrypted_again = encrypt_secret(encrypted, secret_key=self.secret_key)
        self.assertEqual(encrypted, encrypted_again)

        # Correct key decrypts
        self.assertEqual(decrypt_secret(encrypted, secret_key=self.secret_key), plain)

        # Wrong SECRET_KEY cannot decrypt
        self.assertEqual(decrypt_secret(encrypted, secret_key="completely-different-key"), "")

        # Tampered ciphertext fails MAC verification
        parts = encrypted.split("$")
        tampered = f"{parts[0]}${parts[1]}${'00' * (len(parts[2]) // 2)}${parts[3]}"
        self.assertEqual(decrypt_secret(tampered, secret_key=self.secret_key), "")

    def test_crud_all_tables_and_clear_activity_logs(self) -> None:
        # 1. instances
        inst = self.db.upsert_instance(
            instance_id="main",
            name="Principal",
            map_name="TheIsland",
            alt_save_dir="SavedArks",
            server_port=7777,
            query_port=27015,
            rcon_port=27020,
            max_players=30,
            config={"pvp": False},
        )
        self.assertEqual(inst["id"], "main")
        self.assertEqual(inst["max_players"], 30)
        self.assertEqual(len(self.db.list_instances()), 1)

        # 2. tasks
        saved_task = self.db.upsert_task(
            "main",
            {
                "id": "nightly-save",
                "name": "Guardado Nocturno",
                "action": "command",
                "command": "SaveWorld",
                "pre_command": "Broadcast Guardando...",
                "pre_command_delay_seconds": 15,
                "post_command": "Broadcast Listo",
                "schedule_type": "cron",
                "cron_expression": "0 4 * * *",
                "enabled": True,
            },
        )
        self.assertEqual(saved_task["id"], "nightly-save")
        self.assertEqual(saved_task["pre_command_delay_seconds"], 15)
        self.assertEqual(len(self.db.load_tasks("main")), 1)
        self.assertTrue(self.db.delete_task("main", "nightly-save"))
        self.assertEqual(len(self.db.load_tasks("main")), 0)

        # 3. activity_logs + clear helper
        self.db.add_activity_log(
            {"category": "Servidor", "action": "start", "message": "Servidor iniciado", "level": "success"},
            instance_id="main",
        )
        self.db.add_activity_log(
            {"category": "Jugadores", "action": "join", "message": "Survivor conectado", "level": "info"},
            instance_id="main",
        )
        self.assertEqual(len(self.db.load_activity_logs("main")), 2)
        self.assertEqual(len(self.db.load_activity_logs("main", category="Jugadores")), 1)
        cleared = self.db.clear_activity_logs("main")
        self.assertEqual(cleared, 2)
        self.assertEqual(len(self.db.load_activity_logs("main")), 0)

        # 4. webhooks (encrypted at rest)
        wh_url = "https://discord.com/api/webhooks/999888/secret-webhook-xyz"
        self.db.save_webhook("main", {"url": wh_url, "enabled": True, "language": "es", "events": {"start": True}})
        # Inspect raw SQLite row to confirm plaintext URL is NOT stored
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_url_enc = raw_conn.execute(
                "SELECT url_enc FROM webhooks WHERE instance_id = 'main'"
            ).fetchone()[0]
        finally:
            raw_conn.close()
        self.assertTrue(raw_url_enc.startswith(ENC_PREFIX))
        self.assertNotIn("secret-webhook-xyz", raw_url_enc)
        wh_loaded = self.db.get_webhook("main")
        self.assertIsNotNone(wh_loaded)
        assert wh_loaded is not None
        self.assertEqual(wh_loaded["url"], wh_url)
        self.assertTrue(wh_loaded["enabled"])

        # 5. players
        self.db.upsert_player(
            "main",
            "76561198000000001",
            {"name": "Helena", "tribe_name": "Alpha", "last_timestamp": 1700000000.0, "playtime_seconds": 3600},
        )
        players = self.db.load_players("main")
        self.assertIn("76561198000000001", players)
        self.assertEqual(players["76561198000000001"]["name"], "Helena")

        # 6. revoked_tokens
        future = time.time() + 3600
        self.db.add_revoked_token("tok-abc-123", expires_at=future)
        self.assertTrue(self.db.is_token_revoked("tok-abc-123"))
        self.assertFalse(self.db.is_token_revoked("tok-other"))
        self.db.add_revoked_token("tok-expired", expires_at=time.time() - 10)
        pruned = self.db.prune_revoked_tokens()
        self.assertGreaterEqual(pruned, 1)

        # 7. instance_alerts
        aid = self.db.create_instance_alert(
            "main", "crash_loop", "critical", "Crash-Loop", "El servidor se reinició 3 veces."
        )
        self.assertGreater(aid, 0)
        active_alerts = self.db.list_active_instance_alerts("main")
        self.assertEqual(len(active_alerts), 1)
        self.assertTrue(self.db.dismiss_instance_alert("main", aid))
        self.assertEqual(len(self.db.list_active_instance_alerts("main")), 0)

    def test_consistent_wal_backup(self) -> None:
        self.db.upsert_instance("main", "Principal", map_name="Ragnarok")
        self.db.set_meta_secret("api_token", "secret-backup-value")
        self.db.add_activity_log(
            {"category": "Respaldos", "action": "backup", "message": "Prueba WAL", "level": "info"},
            instance_id="main",
        )

        backup_path = self.tmp_dir / "backups" / "arkmanager_backup.db"
        created = self.db.create_backup_file(backup_path)
        self.assertTrue(created.exists())

        conn = sqlite3.connect(str(created))
        try:
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            self.assertEqual(str(integrity).lower(), "ok")
            inst_row = conn.execute("SELECT map_name FROM instances WHERE id = 'main'").fetchone()
            self.assertEqual(inst_row[0], "Ragnarok")
            raw_secret = conn.execute("SELECT value FROM kv_meta WHERE key = 'api_token'").fetchone()[0]
            self.assertTrue(str(raw_secret).startswith(ENC_PREFIX))
            self.assertEqual(decrypt_secret(raw_secret, secret_key=self.secret_key), "secret-backup-value")
        finally:
            conn.close()


class TestDatabaseJsonMigration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ark_mig_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.ark_data_dir = self.tmp_dir / "ark_data"
        self.ark_data_dir.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.ark_data_dir / ".ark_state"
        self.db_path = self.state_dir / "arkmanager.db"
        self.secret_key = "test-migration-secret-key-b2"
        self.settings = SimpleNamespace(
            base_dir=self.tmp_dir,
            ark_data_dir=self.ark_data_dir,
            state_dir=self.state_dir,
            db_path=self.db_path,
            secret_key=self.secret_key,
            world="TheIsland",
            session_name="ARK Test Server",
            server_password="srv-pass-initial",
            admin_ark_password="admin-pass-initial",
            max_players=25,
            server_port=7777,
            query_port=27015,
            rcon_port=27020,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write_four_legacy_jsons(self) -> dict:
        panel_cfg = {
            "secret_key": self.secret_key,
            "world": "Ragnarok",
            "session_name": "Cluster Alpha",
            "server_password": "join-secret-password",
            "admin_ark_password": "rcon-admin-secret",
            "max_players": 40,
            "discord_webhook_url": "https://discord.com/api/webhooks/111222/top-secret-token",
            "discord_language": "es",
            "discord_events": {
                "start": True,
                "shutdown": True,
                "backup": True,
                "players": False,
            },
            "schedule_enabled": True,
            "schedule_start": "18:00",
            "schedule_stop": "02:00",
            "schedule_warn_mins": 15,
            "auto_backup_enabled": True,
            "auto_backup_interval_hours": 6,
            "backup_max_count": 12,
            "tasks": [
                {
                    "id": "wipe-weekly",
                    "instance_id": "scorched",
                    "name": "Dino Wipe Semanal",
                    "action": "command",
                    "command": "DestroyWildDinos",
                    "schedule_type": "interval",
                    "interval_minutes": 10080,
                    "enabled": True,
                }
            ],
        }
        cluster_instances = {
            "main": {
                "id": "main",
                "name": "Principal (Ragnarok)",
                "map": "Ragnarok",
                "session_name": "Cluster Alpha",
                "server_port": 7777,
                "query_port": 27015,
                "rcon_port": 27020,
                "rcon_password": "main-rcon-secret",
                "server_password": "main-join-secret",
                "max_players": 40,
                "alt_save_dir": "Ragnarok",
                "is_primary": True,
                "enabled": True,
                "created_at": "2026-01-10 12:00:00",
            },
            "scorched": {
                "id": "scorched",
                "name": "Scorched Earth",
                "map": "ScorchedEarth_P",
                "session_name": "Cluster Alpha - Scorched",
                "server_port": 7779,
                "query_port": 27016,
                "rcon_port": 27021,
                "rcon_password": "scorched-rcon-secret",
                "server_password": "",
                "max_players": 30,
                "alt_save_dir": "ScorchedEarth",
                "is_primary": False,
                "enabled": True,
                "created_at": "2026-01-11 15:30:00",
            },
        }
        players = {
            "76561198000000101": {
                "name": "Helena",
                "steam_id": "76561198000000101",
                "first_seen": "10/01/2026 14:00",
                "last_seen": "15/01/2026 22:15",
                "last_ts": 1768515300.0,
                "banned": False,
            },
            "76561198000000202": {
                "name": "Rockwell",
                "steam_id": "76561198000000202",
                "first_seen": "11/01/2026 09:00",
                "last_seen": "14/01/2026 19:00",
                "last_ts": 1768417200.0,
                "banned": True,
            },
        }
        activity_logs = [
            {
                "timestamp": "15/01/2026 22:20:00",
                "unix_time": 1768515600.0,
                "category": "Jugadores",
                "message": "Superviviente Helena conectado",
                "user": "Sistema",
            },
            {
                "timestamp": "15/01/2026 21:00:00",
                "unix_time": 1768510800.0,
                "category": "Servidor",
                "message": "Servidor iniciado correctamente",
                "user": "admin",
            },
            {
                "timestamp": "15/01/2026 20:00:00",
                "unix_time": 1768507200.0,
                "category": "Respaldos",
                "message": "Respaldo automático creado",
                "user": "Sistema",
            },
        ]

        files = {
            "ark_panel_config.json": panel_cfg,
            "ark_cluster_instances.json": cluster_instances,
            "ark_players.json": players,
            "activity_logs.json": activity_logs,
        }
        for fname, content in files.items():
            (self.ark_data_dir / fname).write_text(
                json.dumps(content, indent=2, ensure_ascii=False), encoding="utf-8"
            )
        return files

    def test_full_migration_backup_and_idempotency(self) -> None:
        original_payloads = self._write_four_legacy_jsons()
        original_bytes = {
            fname: (self.ark_data_dir / fname).read_bytes()
            for fname in original_payloads
        }

        db = ArkDatabase(auto_init=False)
        res1 = db.bootstrap_and_migrate(self.settings)

        self.assertFalse(res1["skipped"])
        self.assertTrue(res1["done"])
        self.assertEqual(res1["errors"], {})
        self.assertEqual(db.get_journal_mode(), "wal")
        self.assertEqual(db.check_integrity(), "ok")

        # 1. Backup directory created with all 4 files intact
        backup_dirs = sorted(self.state_dir.glob("json_migration_backup_*"))
        self.assertEqual(len(backup_dirs), 1)
        backup_dir = backup_dirs[0]
        for fname, expected_bytes in original_bytes.items():
            backup_file = backup_dir / fname
            self.assertTrue(backup_file.exists(), f"Missing backup file {fname}")
            self.assertEqual(backup_file.read_bytes(), expected_bytes)
            # Originals untouched
            self.assertEqual((self.ark_data_dir / fname).read_bytes(), expected_bytes)

        # 2. Verify migrated data & exact counts
        instances = db.list_instances()
        self.assertEqual(len(instances), 2)
        inst_by_id = {i["id"]: i for i in instances}
        self.assertIn("main", inst_by_id)
        self.assertIn("scorched", inst_by_id)
        self.assertEqual(inst_by_id["scorched"]["map_name"], "ScorchedEarth_P")
        # Instance secrets encrypted with enc1$
        self.assertTrue(inst_by_id["main"]["config"]["rcon_password"].startswith(ENC_PREFIX))
        self.assertNotIn("main-rcon-secret", inst_by_id["main"]["config_json"])
        self.assertEqual(
            db.decrypt_value(inst_by_id["main"]["config"]["rcon_password"]),
            "main-rcon-secret",
        )

        # runtime_config in kv_meta with secrets encrypted
        raw_rc = db.get_meta("runtime_config")
        self.assertIsNotNone(raw_rc)
        assert raw_rc is not None
        self.assertNotIn("top-secret-token", raw_rc)
        self.assertNotIn("rcon-admin-secret", raw_rc)
        self.assertNotIn("join-secret-password", raw_rc)
        rc_obj = db.get_meta_json("runtime_config")
        self.assertEqual(rc_obj["world"], "Ragnarok")
        self.assertTrue(rc_obj["discord_webhook_url"].startswith(ENC_PREFIX))

        # webhooks table with URL encrypted at rest and decrypted on read
        raw_conn = sqlite3.connect(str(self.db_path))
        try:
            raw_wh_url = raw_conn.execute(
                "SELECT url_enc FROM webhooks WHERE instance_id = 'main'"
            ).fetchone()[0]
        finally:
            raw_conn.close()
        self.assertTrue(raw_wh_url.startswith(ENC_PREFIX))
        self.assertNotIn("top-secret-token", raw_wh_url)
        wh = db.get_webhook("main")
        self.assertIsNotNone(wh)
        assert wh is not None
        self.assertEqual(
            wh["url"], "https://discord.com/api/webhooks/111222/top-secret-token"
        )
        self.assertEqual(wh["language"], "es")
        self.assertTrue(wh["events"]["backup"])

        # tasks table (FK to 'scorched')
        scorched_tasks = db.load_tasks("scorched")
        self.assertEqual(len(scorched_tasks), 1)
        self.assertEqual(scorched_tasks[0]["id"], "wipe-weekly")

        # players table
        players = db.load_players("main")
        self.assertEqual(len(players), 2)
        self.assertEqual(players["76561198000000101"]["name"], "Helena")
        self.assertAlmostEqual(players["76561198000000101"]["last_timestamp"], 1768515300.0)
        self.assertTrue(players["76561198000000202"]["banned"])

        # activity_logs table
        logs = db.load_activity_logs("main", limit=50)
        self.assertEqual(len(logs), 3)
        self.assertEqual(logs[0]["category"], "Jugadores")

        # Migration flag saved in kv_meta
        flag = db.get_meta_json(MIGRATION_FLAG_KEY)
        self.assertIsNotNone(flag)
        self.assertTrue(flag["done"])
        self.assertEqual(flag["counts"]["instances"], 2)
        self.assertEqual(flag["counts"]["players"], 2)
        self.assertEqual(flag["counts"]["activity_logs"], 3)
        self.assertEqual(flag["counts"]["webhooks"], 1)
        self.assertEqual(flag["counts"]["tasks"], 1)

        # 3. Mutate SQLite data (edit & delete) and re-run bootstrap_and_migrate()
        db.upsert_player(
            "main",
            "76561198000000101",
            {"name": "Helena-Edited", "last_timestamp": 1768999999.0},
        )
        self.assertTrue(db.delete_player("main", "76561198000000202"))
        self.assertTrue(db.delete_task("scorched", "wipe-weekly"))
        db.add_activity_log(
            {"category": "Sistema", "message": "Post-migration event", "user": "admin"},
            instance_id="main",
        )

        res2 = db.bootstrap_and_migrate(self.settings)
        self.assertTrue(res2["skipped"])
        self.assertTrue(res2["already_migrated"])
        self.assertIsNone(res2["backup_dir"])

        # Still only 1 backup directory
        self.assertEqual(len(list(self.state_dir.glob("json_migration_backup_*"))), 1)
        # No duplicated activity_logs (3 migrated + 1 added = 4)
        self.assertEqual(len(db.load_activity_logs("main", limit=50)), 4)
        # Mutations preserved (not reverted)
        players_after = db.load_players("main")
        self.assertEqual(len(players_after), 1)
        self.assertEqual(players_after["76561198000000101"]["name"], "Helena-Edited")
        self.assertEqual(len(db.load_tasks("scorched")), 0)

    def test_empty_directory_initializes_cleanly_without_backup(self) -> None:
        db = ArkDatabase(auto_init=False)
        res = db.bootstrap_and_migrate(self.settings)

        self.assertFalse(res["skipped"])
        self.assertTrue(res["done"])
        self.assertIsNone(res["backup_dir"])
        self.assertEqual(db.get_journal_mode(), "wal")
        self.assertEqual(db.check_integrity(), "ok")
        self.assertEqual(list(self.state_dir.glob("json_migration_backup_*")), [])

        # Fresh installs start with an empty cluster (0 maps) until the user creates one
        instances = db.list_instances()
        self.assertEqual(len(instances), 0)

        flag = db.get_meta_json(MIGRATION_FLAG_KEY)
        self.assertTrue(flag["done"])

    def test_partial_and_corrupted_json_does_not_crash_or_duplicate(self) -> None:
        # 1 valid (activity_logs), 1 empty (ark_panel_config), 1 missing (ark_cluster_instances), 1 corrupt (ark_players)
        (self.ark_data_dir / "ark_panel_config.json").write_text("   ", encoding="utf-8")
        (self.ark_data_dir / "activity_logs.json").write_text(
            json.dumps(
                [
                    {
                        "timestamp": "15/01/2026 10:00:00",
                        "unix_time": 1768471200.0,
                        "category": "Servidor",
                        "message": "Evento único",
                        "user": "Sistema",
                    }
                ]
            ),
            encoding="utf-8",
        )
        (self.ark_data_dir / "ark_players.json").write_text("{corrupt json", encoding="utf-8")

        db = ArkDatabase(auto_init=False)
        res1 = db.bootstrap_and_migrate(self.settings)

        # Panel startup did not crash; error recorded; migration NOT marked done
        self.assertFalse(res1["done"])
        self.assertIn("ark_players.json", res1["errors"])
        self.assertIsNone(db.get_meta_json(MIGRATION_FLAG_KEY))
        self.assertEqual(len(db.load_activity_logs("main")), 1)

        # Fix the corrupted file and re-run: players imported, activity_logs NOT duplicated, no 2nd backup
        (self.ark_data_dir / "ark_players.json").write_text(
            json.dumps(
                {
                    "76561198000000999": {
                        "name": "MeiYin",
                        "steam_id": "76561198000000999",
                        "last_ts": 1768471500.0,
                    }
                }
            ),
            encoding="utf-8",
        )
        res2 = db.bootstrap_and_migrate(self.settings)
        self.assertTrue(res2["done"])
        self.assertEqual(res2["errors"], {})
        self.assertEqual(len(db.load_activity_logs("main")), 1)
        self.assertIn("76561198000000999", db.load_players("main"))
        self.assertEqual(len(list(self.state_dir.glob("json_migration_backup_*"))), 1)
        self.assertTrue(db.get_meta_json(MIGRATION_FLAG_KEY)["done"])


if __name__ == "__main__":
    unittest.main()
