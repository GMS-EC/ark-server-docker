import asyncio
import io
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from app.config import Settings, settings
from app.core.backup_manager import BackupManager, backup_manager
from app.core.database import ArkDatabase, db, decrypt_secret, encrypt_secret
from app.core.task_scheduler import TaskScheduler


def _add_tar_file(tar: tarfile.TarFile, arcname: str, data: bytes) -> None:
    info = tarfile.TarInfo(name=arcname)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


class TestAuditFixes(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.backup_dir = self.tmp_path / "backups"
        self.data_dir = self.tmp_path / "ark_data"
        self.state_dir = self.tmp_path / "state"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)

        self._orig_db_path = db.db_path
        self._orig_db_init = db._initialized
        self._orig_db_secret = db._secret_key_override
        self._orig_ark_data_dir = settings.ark_data_dir
        self._orig_backups_dir = settings.backups_dir
        self._orig_state_dir = settings.state_dir
        self._orig_db_path_cfg = settings.db_path
        self._orig_runtime_cfg = dict(settings.runtime_config)

        self.test_db_path = self.state_dir / "arkmanager.db"
        db.rebind(self.test_db_path, secret_key="unit-test-secret-key")
        settings.ark_data_dir = self.data_dir
        settings.backups_dir = self.backup_dir
        settings.state_dir = self.state_dir
        settings.db_path = self.test_db_path

        self.bm = BackupManager()
        self.bm.backup_dir = self.backup_dir
        self.bm.saved_dir = self.data_dir / "ShooterGame" / "Saved"

    def tearDown(self):
        settings.ark_data_dir = self._orig_ark_data_dir
        settings.backups_dir = self._orig_backups_dir
        settings.state_dir = self._orig_state_dir
        settings.db_path = self._orig_db_path_cfg
        settings.runtime_config = self._orig_runtime_cfg
        db.db_path = self._orig_db_path
        db._initialized = self._orig_db_init
        db._secret_key_override = self._orig_db_secret
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Path traversal & symlink protection in BackupManager
    # ------------------------------------------------------------------
    def test_backup_path_traversal_and_symlinks_rejected(self):
        outside_file = self.tmp_path / "evil.tar.gz"
        outside_file.write_bytes(b"secret")
        nested_dir = self.backup_dir / "a"
        nested_dir.mkdir(parents=True, exist_ok=True)
        nested_file = nested_dir / "b.tar.gz"
        nested_file.write_bytes(b"nested")

        bad_names = [
            "../evil.tar.gz",
            "..\\evil.tar.gz",
            "a/b.tar.gz",
            "a\\b.tar.gz",
            str(outside_file.resolve()),
            "/etc/passwd",
            "bad\x00name.tar.gz",
            "",
            ".",
            "..",
        ]

        for bad in bad_names:
            self.assertIsNone(self.bm.get_backup_path(bad), f"get_backup_path should reject {bad!r}")
            self.assertFalse(self.bm.delete_backup(bad), f"delete_backup should reject {bad!r}")
            res = asyncio.run(self.bm.restore_backup(bad))
            self.assertFalse(res.get("success"), f"restore_backup should reject {bad!r}")

        self.assertTrue(outside_file.exists(), "Outside file must not be deleted")
        self.assertTrue(nested_file.exists(), "Nested file must not be deleted")

        # Symlink test (real symlink if OS allows, plus mocked is_symlink fallback)
        link_path = self.backup_dir / "symlink_backup.tar.gz"
        created_real_symlink = False
        try:
            os.symlink(outside_file, link_path)
            created_real_symlink = True
        except OSError:
            created_real_symlink = False

        if created_real_symlink:
            self.assertIsNone(self.bm.get_backup_path("symlink_backup.tar.gz"))
            self.assertFalse(self.bm.delete_backup("symlink_backup.tar.gz"))
            res = asyncio.run(self.bm.restore_backup("symlink_backup.tar.gz"))
            self.assertFalse(res.get("success"))
            self.assertTrue(outside_file.exists())
        else:
            legit = self.backup_dir / "fake_symlink.tar.gz"
            legit.write_bytes(b"dummy")
            with patch.object(Path, "is_symlink", return_value=True):
                self.assertIsNone(self.bm.get_backup_path("fake_symlink.tar.gz"))
                self.assertFalse(self.bm.delete_backup("fake_symlink.tar.gz"))
                res = asyncio.run(self.bm.restore_backup("fake_symlink.tar.gz"))
                self.assertFalse(res.get("success"))
            self.assertTrue(legit.exists())

    # ------------------------------------------------------------------
    # 2. TarSlip protection + legitimate archive extraction
    # ------------------------------------------------------------------
    def _build_tar(self, filename: str, builder_fn) -> Path:
        tar_path = self.backup_dir / filename
        with tarfile.open(tar_path, "w:gz") as tar:
            builder_fn(tar)
        return tar_path

    def test_tarslip_malicious_archives_rejected_before_extraction(self):
        escape_marker = self.data_dir / "escape.txt"
        saved_marker = self.data_dir / "ShooterGame" / "Saved" / "SavedArks" / "ShouldNotExist.ark"

        # Case A: ../escape.txt (with a benign member before it to verify atomic pre-validation)
        def build_traversal(tar: tarfile.TarFile):
            _add_tar_file(tar, "Saved/SavedArks/ShouldNotExist.ark", b"arkdata")
            _add_tar_file(tar, "../escape.txt", b"pwned")

        self._build_tar("tarslip_traversal.tar.gz", build_traversal)

        # Case B: absolute path
        def build_abs(tar: tarfile.TarFile):
            _add_tar_file(tar, "Saved/SavedArks/ShouldNotExist.ark", b"arkdata")
            _add_tar_file(tar, "/tmp/abs_escape.txt", b"pwned")

        self._build_tar("tarslip_abs.tar.gz", build_abs)

        # Case C: symlink member
        def build_symlink(tar: tarfile.TarFile):
            _add_tar_file(tar, "Saved/SavedArks/ShouldNotExist.ark", b"arkdata")
            sym = tarfile.TarInfo(name="Saved/evil_link")
            sym.type = tarfile.SYMTYPE
            sym.linkname = "/etc/passwd"
            tar.addfile(sym)

        self._build_tar("tarslip_symlink.tar.gz", build_symlink)

        # Case D: hardlink member
        def build_hardlink(tar: tarfile.TarFile):
            _add_tar_file(tar, "Saved/SavedArks/ShouldNotExist.ark", b"arkdata")
            lnk = tarfile.TarInfo(name="Saved/evil_hardlink")
            lnk.type = tarfile.LNKTYPE
            lnk.linkname = "../escape.txt"
            tar.addfile(lnk)

        self._build_tar("tarslip_hardlink.tar.gz", build_hardlink)

        with patch("app.core.backup_manager.process_manager.get_status", return_value="OFFLINE"), \
             patch("app.core.backup_manager.process_manager.broadcast_log", new=AsyncMock()), \
             patch("app.core.backup_manager.webhook_manager.notify_restore", new=AsyncMock()):
            for bad_archive in (
                "tarslip_traversal.tar.gz",
                "tarslip_abs.tar.gz",
                "tarslip_symlink.tar.gz",
                "tarslip_hardlink.tar.gz",
            ):
                res = asyncio.run(self.bm.restore_backup(bad_archive))
                self.assertFalse(res.get("success"), f"Malicious archive {bad_archive} must be rejected")
                self.assertFalse(escape_marker.exists(), f"Escape file created by {bad_archive}")
                self.assertFalse(saved_marker.exists(), f"Partial extraction occurred for {bad_archive}")

    def test_legitimate_tar_backup_restores_cleanly(self):
        def build_legit(tar: tarfile.TarFile):
            _add_tar_file(tar, "Saved/SavedArks/TheIsland.ark", b"WORLD_OK")
            _add_tar_file(tar, "Saved/Config/LinuxServer/GameUserSettings.ini", b"[ServerSettings]\n")

        self._build_tar("legit_backup.tar.gz", build_legit)

        with patch("app.core.backup_manager.process_manager.get_status", return_value="OFFLINE"), \
             patch("app.core.backup_manager.process_manager.broadcast_log", new=AsyncMock()), \
             patch("app.core.backup_manager.webhook_manager.notify_restore", new=AsyncMock()):
            res = asyncio.run(self.bm.restore_backup("legit_backup.tar.gz"))

        self.assertTrue(res.get("success"), f"Expected legit restore success, got: {res}")
        restored_ark = self.data_dir / "ShooterGame" / "Saved" / "SavedArks" / "TheIsland.ark"
        restored_ini = self.data_dir / "ShooterGame" / "Saved" / "Config" / "LinuxServer" / "GameUserSettings.ini"
        self.assertTrue(restored_ark.exists())
        self.assertEqual(restored_ark.read_bytes(), b"WORLD_OK")
        self.assertTrue(restored_ini.exists())

    # ------------------------------------------------------------------
    # 3. TaskScheduler execute_task(action="backup") without TypeError
    # ------------------------------------------------------------------
    def test_task_scheduler_backup_action_no_typeerror(self):
        scheduler = TaskScheduler(instance_id="main")
        mock_create = AsyncMock(return_value={"success": True, "filename": "ark_backup_auto.tar.gz"})
        with patch.object(backup_manager, "create_backup", mock_create):
            result = asyncio.run(
                scheduler.execute_task(
                    {
                        "id": "task_backup_1",
                        "name": "Backup Nocturno",
                        "action": "backup",
                        "pre_command": "",
                        "pre_command_delay_seconds": 0,
                        "post_command": "",
                    },
                    instance_id="main",
                )
            )

        self.assertTrue(result.get("success"), f"Expected success, got: {result}")
        self.assertNotIn("error", result)
        mock_create.assert_awaited_once_with("auto", instance_id="main")

    # ------------------------------------------------------------------
    # 4. Bidirectional sync between tasks_config:{iid} and backup_policy:{iid}
    # ------------------------------------------------------------------
    def test_cross_sync_tasks_config_and_backup_policy_main_and_secondary(self):
        scheduler = TaskScheduler(instance_id="main")

        for iid in ("main", "scorchednode"):
            # A) Save via tasks_config -> reflected immediately in backup_policy
            scheduler.save_task_config(
                {
                    "auto_backup_enabled": False,
                    "auto_backup_interval_hours": 12,
                    "backup_max_count": 25,
                    "pre_command": "Broadcast Backup pronto",
                    "pre_command_delay_seconds": 45,
                    "post_command": "Broadcast Backup listo",
                },
                instance_id=iid,
            )
            policy = self.bm.get_policy(instance_id=iid)
            self.assertFalse(policy["auto_backup_enabled"])
            self.assertEqual(policy["auto_backup_interval_hours"], 12)
            self.assertEqual(policy["backup_max_count"], 25)
            self.assertEqual(policy["pre_command"], "Broadcast Backup pronto")
            self.assertEqual(policy["pre_command_delay_seconds"], 45)
            self.assertEqual(policy["post_command"], "Broadcast Backup listo")

            # B) Save via backup_policy -> reflected immediately in tasks_config
            self.bm.save_policy(
                {
                    "auto_backup_enabled": True,
                    "auto_backup_interval_hours": 4,
                    "backup_max_count": 15,
                    "pre_command": "SaveWorld",
                    "pre_command_delay_seconds": 10,
                    "post_command": "ServerChat Done",
                },
                instance_id=iid,
            )
            tcfg = scheduler.get_task_config(instance_id=iid)
            self.assertTrue(tcfg["auto_backup_enabled"])
            self.assertEqual(tcfg["auto_backup_interval_hours"], 4)
            self.assertEqual(tcfg["backup_max_count"], 15)
            self.assertEqual(tcfg["pre_command"], "SaveWorld")
            self.assertEqual(tcfg["pre_command_delay_seconds"], 10)
            self.assertEqual(tcfg["post_command"], "ServerChat Done")

        # Verify instance isolation: changing scorchednode did not overwrite main
        self.bm.save_policy({"auto_backup_interval_hours": 24, "backup_max_count": 5}, instance_id="scorchednode")
        self.assertEqual(scheduler.get_task_config("scorchednode")["auto_backup_interval_hours"], 24)
        self.assertEqual(scheduler.get_task_config("main")["auto_backup_interval_hours"], 4)

    # ------------------------------------------------------------------
    # 5. SECRET_KEY persistence in <state_dir>/.secret_key & env priority
    # ------------------------------------------------------------------
    def test_secret_key_persistence_and_env_priority(self):
        iso_state = self.tmp_path / "secret_state"
        iso_data = self.tmp_path / "secret_data"
        iso_backups = self.tmp_path / "secret_backups"
        iso_clusters = self.tmp_path / "secret_clusters"
        iso_db = iso_state / "arkmanager.db"
        iso_data.mkdir(parents=True, exist_ok=True)
        iso_backups.mkdir(parents=True, exist_ok=True)
        iso_clusters.mkdir(parents=True, exist_ok=True)

        env_base = {
            "ARK_DATA_DIR": str(iso_data),
            "BACKUP_DIR": str(iso_backups),
            "CLUSTER_DIR_OVERRIDE": str(iso_clusters),
            "ARK_STATE_DIR": str(iso_state),
            "ARK_DB_PATH": str(iso_db),
        }

        # 1) First boot without SECRET_KEY env: __init__ must NOT create state_dir/.secret_key
        with patch.dict(os.environ, env_base, clear=False):
            os.environ.pop("SECRET_KEY", None)
            s1 = Settings()
            self.assertFalse((iso_state / ".secret_key").exists(), "__init__ must not write .secret_key")

            # Real startup persists .secret_key
            persisted_key = s1.ensure_persisted_secret_key()
            self.assertTrue((iso_state / ".secret_key").exists())
            self.assertEqual((iso_state / ".secret_key").read_text(encoding="utf-8").strip(), persisted_key)

            # Encrypt secret with s1.secret_key and store in isolated SQLite
            iso_db_obj = ArkDatabase(db_path=iso_db, secret_key=s1.secret_key, auto_init=True)
            enc_val = encrypt_secret("super-secret-webhook-url", secret_key=s1.secret_key)
            self.assertTrue(enc_val.startswith("enc1$"))
            iso_db_obj.set_meta("test_enc", enc_val)

            # 2) Simulated restart without SECRET_KEY env -> reloads same key from .secret_key
            s2 = Settings()
            self.assertEqual(s2.secret_key, persisted_key)
            loaded_enc = iso_db_obj.get_meta("test_enc")
            self.assertEqual(decrypt_secret(loaded_enc, secret_key=s2.secret_key), "super-secret-webhook-url")

            # 3) Explicit SECRET_KEY env takes priority over .secret_key
            with patch.dict(os.environ, {"SECRET_KEY": "explicit-env-secret-key"}, clear=False):
                s3 = Settings()
                self.assertEqual(s3.secret_key, "explicit-env-secret-key")
                self.assertEqual(s3.ensure_persisted_secret_key(), "explicit-env-secret-key")


if __name__ == "__main__":
    unittest.main()
