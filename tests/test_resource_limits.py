import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.config import settings
from app.core.database import db as shared_db
from app.core.file_manager import file_manager
from app.core.metrics_manager import metrics_manager
from app.core.rbac_manager import rbac_manager
from app.core.security import _ip_security_tracker
from app.main import app


class TestResourceLimits(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="ark_limits_test_")
        self.tmp_dir = Path(self._tmp.name)
        self.ark_dir = self.tmp_dir / "ark"
        self.backups_dir = self.tmp_dir / "backups"
        self.cluster_dir = self.tmp_dir / "clusters"
        self.ark_dir.mkdir(parents=True, exist_ok=True)
        self.backups_dir.mkdir(parents=True, exist_ok=True)
        self.cluster_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.tmp_dir / ".ark_state" / "arkmanager.db"

        self._orig_ark_dir = settings.ark_data_dir
        self._orig_backups_dir = settings.backups_dir
        self._orig_cluster_dir = settings.cluster_dir
        self._orig_fm_base = file_manager.base_dir
        self._orig_db_path = shared_db.db_path
        self._orig_db_init = shared_db._initialized
        self._orig_db_secret = shared_db._secret_key_override
        self._orig_env = {
            k: os.environ.get(k) for k in ("CPU_LIMIT", "MEM_LIMIT", "DISK_QUOTA_GB")
        }

        settings.ark_data_dir = self.ark_dir
        settings.backups_dir = self.backups_dir
        settings.cluster_dir = self.cluster_dir
        file_manager.base_dir = self.ark_dir
        shared_db.rebind(self.db_path, secret_key="limits-test-secret")
        _ip_security_tracker.clear()

        self.owner_user = "owner_limits"
        self.owner_pass = "LimitsPass!2026"
        rbac_manager.bootstrap_defaults(
            SimpleNamespace(panel_user=self.owner_user, panel_password=self.owner_pass)
        )
        self.client = TestClient(app)
        res = self.client.post(
            "/login",
            data={"username": self.owner_user, "password": self.owner_pass},
            follow_redirects=False,
        )
        self.assertEqual(res.status_code, 302)

    def tearDown(self) -> None:
        for k, v in self._orig_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        settings.ark_data_dir = self._orig_ark_dir
        settings.backups_dir = self._orig_backups_dir
        settings.cluster_dir = self._orig_cluster_dir
        file_manager.base_dir = self._orig_fm_base
        shared_db.db_path = self._orig_db_path
        shared_db._initialized = self._orig_db_init
        shared_db._secret_key_override = self._orig_db_secret
        metrics_manager._last_metrics = None
        _ip_security_tracker.clear()
        self._tmp.cleanup()

    def test_env_limits_reflected_in_global_metrics(self) -> None:
        os.environ["CPU_LIMIT"] = "2.5"
        os.environ["MEM_LIMIT"] = "6g"
        os.environ["DISK_QUOTA_GB"] = "25"
        metrics_manager._last_metrics = None

        self.assertEqual(settings.cpu_limit, 2.5)
        self.assertEqual(settings.mem_limit_bytes, 6 * (1024 ** 3))
        self.assertEqual(settings.disk_quota_gb, 25.0)

        res = self.client.get("/api/metrics/global")
        self.assertEqual(res.status_code, 200)
        cur = res.json()["current"]
        self.assertEqual(cur["cpu_limit_cores"], 2.5)
        self.assertEqual(cur["disk_quota_gb"], 25.0)
        self.assertEqual(cur["limits"]["cpu_limit"], 2.5)
        self.assertEqual(cur["limits"]["disk_quota_gb"], 25.0)

    def test_disk_quota_blocks_oversized_upload_and_allows_when_disabled(self) -> None:
        # Cuota muy pequeña (~10 KB) para probar rechazo 507 sin escribir gigabytes
        os.environ["DISK_QUOTA_GB"] = "0.00001"  # ~10.7 KB
        # Usamos check_disk_quota directamente y también vía POST /api/files/upload
        big_payload = b"A" * (64 * 1024)  # 64 KB > cuota
        res_507 = self.client.post(
            "/api/files/upload",
            data={"path": ""},
            files={"file": ("too_big.txt", big_payload, "text/plain")},
        )
        self.assertEqual(res_507.status_code, 507)
        self.assertFalse((self.ark_dir / "too_big.txt").exists())

        # Subida fragmentada también rechaza 507
        res_chunk_507 = self.client.post(
            "/api/files/upload/chunk",
            data={
                "path": "",
                "upload_id": "quota-test-chunk-01",
                "filename": "chunk_big.txt",
                "chunk_index": "0",
                "total_chunks": "1",
                "total_size": str(len(big_payload)),
            },
            files={"file": ("chunk_big.txt", big_payload, "application/octet-stream")},
        )
        self.assertEqual(res_chunk_507.status_code, 507)

        # Desactivar cuota (DISK_QUOTA_GB=0) -> permite la subida
        os.environ["DISK_QUOTA_GB"] = "0"
        res_ok = self.client.post(
            "/api/files/upload",
            data={"path": ""},
            files={"file": ("allowed.txt", b"hello ark", "text/plain")},
        )
        self.assertEqual(res_ok.status_code, 200)
        self.assertTrue((self.ark_dir / "allowed.txt").exists())


if __name__ == "__main__":
    unittest.main()
