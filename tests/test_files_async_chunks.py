import asyncio
import atexit
import hashlib
import io
import os
import stat
import tempfile
import time
import unittest
import zipfile
from pathlib import Path

# Asegurar que importar app.main / settings / db nunca cree data/.ark_state/ en el repo
_TEST_BOOTSTRAP_TMP = tempfile.TemporaryDirectory(prefix="ark_test_files_bootstrap_")
atexit.register(_TEST_BOOTSTRAP_TMP.cleanup)
os.environ.setdefault("ARK_STATE_DIR", str(Path(_TEST_BOOTSTRAP_TMP.name) / "state"))
os.environ.setdefault("ARK_DB_PATH", str(Path(_TEST_BOOTSTRAP_TMP.name) / "state" / "arkmanager.db"))

from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient

from app.config import settings
from app.core.database import db
from app.core.file_manager import FileManager, cleanup_temp_file, file_manager
from app.core.instance_context import instance_scope
from app.core.security import SESSION_COOKIE_NAME, create_session_token
from app.main import app


def _make_upload_file(filename: str, data: bytes) -> UploadFile:
    return UploadFile(filename=filename, file=io.BytesIO(data))


def _wait_job_done(fm: FileManager, instance_id: str, timeout: float = 10.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        last = fm.get_job_status(instance_id)
        if not last.get("is_running") and last.get("status") in ("completed", "failed"):
            return last
        time.sleep(0.02)
    return last


class TestFileManagerChunksJobsAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name) / "ark_root"
        self.root.mkdir(parents=True, exist_ok=True)
        self.outside = Path(self._tmp.name) / "outside_secret"
        self.outside.mkdir(parents=True, exist_ok=True)
        (self.outside / "secret.txt").write_text("TOP_SECRET_OUTSIDE", encoding="utf-8")

        self.fm = FileManager()
        self.fm.base_dir = self.root

    def tearDown(self) -> None:
        self.fm.reset_jobs()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. Subida multi-chunk (3+ fragmentos) y reintento idempotente
    # ------------------------------------------------------------------
    def test_multichunk_upload_sha256_integrity_and_cleanup(self) -> None:
        payload = os.urandom(150_000)  # 3 fragmentos de 50 KB
        expected_sha = hashlib.sha256(payload).hexdigest()
        chunk_size = 50_000
        total_chunks = 3
        upload_id = "upload_valid_001"

        async def _run():
            last_res = None
            for idx in range(total_chunks):
                offset = idx * chunk_size
                piece = payload[offset:offset + chunk_size]
                res = await self.fm.save_upload_chunk(
                    relative_dir="",
                    upload_id=upload_id,
                    filename="map_save.ark",
                    chunk_index=idx,
                    total_chunks=total_chunks,
                    total_size=len(payload),
                    file=_make_upload_file("map_save.ark", piece),
                    chunk_offset=offset,
                )
                last_res = res
                if idx < total_chunks - 1:
                    self.assertEqual(res["status"], "chunk_ok")
                    self.assertFalse(res["completed"])
            return last_res

        final = asyncio.run(_run())
        self.assertEqual(final["status"], "completed")
        self.assertTrue(final["completed"])
        self.assertEqual(final["size"], len(payload))

        dest = self.root / "map_save.ark"
        self.assertTrue(dest.is_file())
        self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), expected_sha)

        # No deben quedar archivos .part en staging
        part_files = list(self.root.glob(".ark_upload_*.part"))
        self.assertEqual(part_files, [])

    def test_chunk_idempotent_retry_intermediate_and_first(self) -> None:
        payload = (b"CHUNK0-" * 2000) + (b"CHUNK1-" * 2000) + (b"CHUNK2-" * 2000) + b"TAIL"
        expected_sha = hashlib.sha256(payload).hexdigest()
        c0 = payload[:14_000]
        c1 = payload[14_000:28_000]
        c2 = payload[28_000:]
        upload_id = "upload_retry_002"

        async def _run():
            # Enviar chunk 0
            r0 = await self.fm.save_upload_chunk(
                "", upload_id, "retry.bin", 0, 3, len(payload), _make_upload_file("retry.bin", c0), chunk_offset=0
            )
            self.assertFalse(r0["completed"])

            # Enviar chunk 1
            r1 = await self.fm.save_upload_chunk(
                "", upload_id, "retry.bin", 1, 3, len(payload), _make_upload_file("retry.bin", c1), chunk_offset=14_000
            )
            self.assertFalse(r1["completed"])

            # Reintentar chunk 1 (intermedio ya escrito) y reintentar chunk 0
            r1_dup = await self.fm.save_upload_chunk(
                "", upload_id, "retry.bin", 1, 3, len(payload), _make_upload_file("retry.bin", c1), chunk_offset=14_000
            )
            self.assertFalse(r1_dup["completed"])
            self.assertEqual(r1_dup["bytes_received"], 28_000)

            r0_dup = await self.fm.save_upload_chunk(
                "", upload_id, "retry.bin", 0, 3, len(payload), _make_upload_file("retry.bin", c0), chunk_offset=0
            )
            self.assertFalse(r0_dup["completed"])
            self.assertEqual(r0_dup["bytes_received"], 28_000)

            # Enviar chunk 2 final
            return await self.fm.save_upload_chunk(
                "", upload_id, "retry.bin", 2, 3, len(payload), _make_upload_file("retry.bin", c2), chunk_offset=28_000
            )

        final = asyncio.run(_run())
        self.assertTrue(final["completed"])
        dest = self.root / "retry.bin"
        self.assertEqual(dest.stat().st_size, len(payload))
        self.assertEqual(hashlib.sha256(dest.read_bytes()).hexdigest(), expected_sha)

    def test_chunk_upload_security_rejections_and_cancel(self) -> None:
        async def _run_cases():
            # upload_id malicioso
            for bad_id in ("../../x", "../escape", "abc", "bad/id/123456"):
                with self.assertRaises(HTTPException) as ctx:
                    await self.fm.save_upload_chunk(
                        "", bad_id, "ok.txt", 0, 1, 4, _make_upload_file("ok.txt", b"test"), chunk_offset=0
                    )
                self.assertEqual(ctx.exception.status_code, 400)

            # Traversal en ruta destino
            with self.assertRaises(HTTPException) as ctx:
                await self.fm.save_upload_chunk(
                    "../../outside_secret", "upload_sec_0001", "ok.txt", 0, 1, 4,
                    _make_upload_file("ok.txt", b"test"), chunk_offset=0
                )
            self.assertEqual(ctx.exception.status_code, 403)

            # Traversal en filename
            with self.assertRaises(HTTPException) as ctx:
                await self.fm.save_upload_chunk(
                    "", "upload_sec_0002", "../../evil.txt", 0, 1, 4,
                    _make_upload_file("evil.txt", b"test"), chunk_offset=0
                )
            self.assertEqual(ctx.exception.status_code, 403)

            # Offset negativo o fuera de rango
            with self.assertRaises(HTTPException) as ctx:
                await self.fm.save_upload_chunk(
                    "", "upload_sec_0003", "ok.txt", 0, 1, 10,
                    _make_upload_file("ok.txt", b"1234"), chunk_offset=-1
                )
            self.assertEqual(ctx.exception.status_code, 400)

            with self.assertRaises(HTTPException) as ctx:
                await self.fm.save_upload_chunk(
                    "", "upload_sec_0004", "ok.txt", 0, 1, 10,
                    _make_upload_file("ok.txt", b"1234"), chunk_offset=9
                )
            self.assertEqual(ctx.exception.status_code, 400)

            # Chunk demasiado grande (> límite configurado)
            old_limit = self.fm._max_chunk_bytes
            self.fm._max_chunk_bytes = 64
            try:
                with self.assertRaises(HTTPException) as ctx:
                    await self.fm.save_upload_chunk(
                        "", "upload_sec_0005", "big.bin", 0, 1, 128,
                        _make_upload_file("big.bin", b"A" * 100), chunk_offset=0
                    )
                self.assertEqual(ctx.exception.status_code, 413)
            finally:
                self.fm._max_chunk_bytes = old_limit

            # PROTECTED_FILES bloqueados
            for prot in ("arkmanager.db", "ark_panel_config.json", ".env"):
                with self.assertRaises(HTTPException) as ctx:
                    await self.fm.save_upload_chunk(
                        "", "upload_sec_0006", prot, 0, 1, 4,
                        _make_upload_file(prot, b"hack"), chunk_offset=0
                    )
                self.assertEqual(ctx.exception.status_code, 403)

            # Cancelación limpia archivo .part
            await self.fm.save_upload_chunk(
                "", "upload_cancel_01", "partial.bin", 0, 2, 10,
                _make_upload_file("partial.bin", b"12345"), chunk_offset=0
            )
            self.assertTrue(len(list(self.root.glob(".ark_upload_*.part"))) == 1)
            cancel_res = self.fm.cancel_upload_chunk("", "upload_cancel_01")
            self.assertEqual(cancel_res["status"], "cancelled")
            self.assertEqual(list(self.root.glob(".ark_upload_*.part")), [])

        asyncio.run(_run_cases())

    # ------------------------------------------------------------------
    # 2. Trabajos en segundo plano (unzip / compress / bulk-compress)
    #    y aislamiento por instance_id
    # ------------------------------------------------------------------
    def test_background_jobs_and_instance_isolation(self) -> None:
        folder = self.root / "world_files"
        folder.mkdir()
        (folder / "a.txt").write_text("alpha" * 500, encoding="utf-8")
        (folder / "b.txt").write_text("beta" * 500, encoding="utf-8")

        # Lanzar compress en instancia scorchednode
        with instance_scope("scorchednode"):
            start_res = self.fm.start_compress_job("world_files")
            self.assertEqual(start_res["status"], "started")
            self.assertEqual(start_res["instance_id"], "scorchednode")
            self.assertEqual(start_res["action"], "compress")

        done_sc = _wait_job_done(self.fm, "scorchednode")
        self.assertEqual(done_sc["status"], "completed")
        self.assertEqual(done_sc["percent"], 100)
        self.assertFalse(done_sc["is_running"])
        self.assertEqual(done_sc["action"], "compress")
        self.assertEqual(done_sc["eta_seconds"], 0.0)
        self.assertIsNone(done_sc["error"])
        self.assertTrue((self.root / "world_files.zip").is_file())

        # Instancia 'main' NO debe ver el trabajo de 'scorchednode'
        main_state = self.fm.get_job_status("main")
        self.assertEqual(main_state["status"], "idle")
        self.assertIsNone(main_state["job_id"])

        # Lanzar unzip en instancia 'main'
        extract_dir = self.root / "extracted_out"
        extract_dir.mkdir()
        with instance_scope("main"):
            u_res = self.fm.start_unzip_job("world_files.zip", "extracted_out")
            self.assertEqual(u_res["action"], "unzip")
            self.assertEqual(u_res["instance_id"], "main")

        done_main = _wait_job_done(self.fm, "main")
        self.assertEqual(done_main["status"], "completed")
        self.assertEqual(done_main["percent"], 100)
        self.assertTrue((extract_dir / "world_files" / "a.txt").is_file())

        # Bulk-compress en segundo plano
        with instance_scope("ragnarok"):
            b_res = self.fm.start_bulk_compress_job(
                ["world_files/a.txt", "world_files/b.txt"],
                target_dir="",
                archive_name="bundle.zip",
            )
            self.assertEqual(b_res["action"], "bulk-compress")
            self.assertEqual(b_res["instance_id"], "ragnarok")

        done_rag = _wait_job_done(self.fm, "ragnarok")
        self.assertEqual(done_rag["status"], "completed")
        self.assertEqual(done_rag["percent"], 100)
        self.assertTrue((self.root / "bundle.zip").is_file())
        with zipfile.ZipFile(self.root / "bundle.zip", "r") as zf:
            self.assertEqual(sorted(zf.namelist()), ["a.txt", "b.txt"])

    # ------------------------------------------------------------------
    # 3. Descarga .zip de carpetas (excluye PROTECTED_FILES y symlinks)
    # ------------------------------------------------------------------
    def test_folder_download_zip_security_and_limits(self) -> None:
        sub = self.root / "configs"
        sub.mkdir()
        (sub / "Game.ini").write_text("[/script/shootergame]\nX=1\n", encoding="utf-8")
        (sub / "nested").mkdir()
        (sub / "nested" / "notes.txt").write_text("hello ark", encoding="utf-8")
        # Archivos protegidos que deben ser excluidos
        (sub / "arkmanager.db").write_bytes(b"SQLITE_SECRET")
        (sub / "ark_panel_config.json").write_text('{"secret":"123"}', encoding="utf-8")
        state_dir = sub / ".ark_state"
        state_dir.mkdir()
        (state_dir / "internal.db").write_bytes(b"STATE_SECRET")

        # Intentar crear symlink que apunta fuera del root (si el SO lo permite)
        symlink_created = False
        try:
            os.symlink(self.outside / "secret.txt", sub / "escape_link.txt")
            symlink_created = True
        except (OSError, NotImplementedError):
            symlink_created = False

        tmp_zip, dl_name = self.fm.create_folder_download_zip("configs")
        try:
            self.assertEqual(dl_name, "configs.zip")
            # El ZIP temporal debe estar fuera del root servido
            self.assertFalse(Path(tmp_zip).resolve().is_relative_to(self.root.resolve()))

            with zipfile.ZipFile(tmp_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("Game.ini", names)
                self.assertIn("nested/notes.txt", names)
                self.assertNotIn("arkmanager.db", names)
                self.assertNotIn("ark_panel_config.json", names)
                self.assertFalse(any(".ark_state" in n for n in names))
                if symlink_created:
                    self.assertNotIn("escape_link.txt", names)
                self.assertEqual(zf.read("nested/notes.txt"), b"hello ark")
        finally:
            cleanup_temp_file(tmp_zip)

        # Verificar límite anti-DoS por cantidad de archivos
        with self.assertRaises(HTTPException) as ctx:
            self.fm.create_folder_download_zip("configs", max_files=1)
        self.assertEqual(ctx.exception.status_code, 413)

        # Verificar límite anti-DoS por tamaño total
        with self.assertRaises(HTTPException) as ctx:
            self.fm.create_folder_download_zip("configs", max_bytes=5)
        self.assertEqual(ctx.exception.status_code, 413)

    # ------------------------------------------------------------------
    # 4. Guardas de seguridad explícitas: ZipSlip, ZipBomb, symlinks,
    #    PROTECTED_FILES (cubre el alcance de test_phase1_security.py)
    # ------------------------------------------------------------------
    def test_security_zipslip_zipbomb_symlinks_and_protected_files(self) -> None:
        # A. ZipSlip
        zipslip_path = self.root / "evil_slip.zip"
        with zipfile.ZipFile(zipslip_path, "w") as zf:
            zf.writestr("../../pwned.txt", "evil")
        with self.assertRaises(HTTPException) as ctx:
            self.fm.extract_zip("evil_slip.zip", "")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("ZipSlip", ctx.exception.detail)
        self.assertFalse((self.root.parent / "pwned.txt").exists())

        # B. ZipBomb (ratio alto de compresión con 2 MB de ceros)
        zipbomb_path = self.root / "evil_bomb.zip"
        with zipfile.ZipFile(zipbomb_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
        with self.assertRaises(HTTPException) as ctx:
            self.fm.extract_zip("evil_bomb.zip", "", max_ratio=50.0)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("ZipBomb", ctx.exception.detail)

        # B2. ZipBomb por tamaño total máximo
        with self.assertRaises(HTTPException) as ctx:
            self.fm.extract_zip("evil_bomb.zip", "", max_bytes=1024)
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("ZipBomb", ctx.exception.detail)

        # C. Symlink dentro del ZIP
        symlink_zip = self.root / "evil_symlink.zip"
        with zipfile.ZipFile(symlink_zip, "w") as zf:
            zi = zipfile.ZipInfo("bad_link")
            zi.create_system = 3  # Unix
            zi.external_attr = (stat.S_IFLNK | 0o777) << 16
            zf.writestr(zi, "/etc/passwd")
        with self.assertRaises(HTTPException) as ctx:
            self.fm.extract_zip("evil_symlink.zip", "")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("enlaces simbólicos", ctx.exception.detail)

        # D. ZIP intentando sobrescribir PROTECTED_FILES
        prot_zip = self.root / "evil_protected.zip"
        with zipfile.ZipFile(prot_zip, "w") as zf:
            zf.writestr("arkmanager.db", b"OVERWRITE")
        with self.assertRaises(HTTPException) as ctx:
            self.fm.extract_zip("evil_protected.zip", "")
        self.assertEqual(ctx.exception.status_code, 403)

        # E. Acceso directo bloqueado a PROTECTED_FILES y .ark_state
        (self.root / "arkmanager.db").write_bytes(b"DB")
        (self.root / ".ark_state").mkdir()
        (self.root / ".ark_state" / "secret.txt").write_text("hidden", encoding="utf-8")

        listing = self.fm.list_directory("")
        listed_names = {i["name"] for i in listing["items"]}
        self.assertNotIn("arkmanager.db", listed_names)
        self.assertNotIn(".ark_state", listed_names)

        for blocked in ("arkmanager.db", ".ark_state/secret.txt", "ark_panel_config.json", "../outside_secret/secret.txt"):
            with self.assertRaises(HTTPException) as ctx:
                self.fm.read_file(blocked)
            self.assertEqual(ctx.exception.status_code, 403)


class TestFilesRouterHTTP(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_root = Path(self._tmp.name)
        self.files_root = self.tmp_root / "ark_files"
        self.files_root.mkdir(parents=True, exist_ok=True)
        self.state_dir = self.tmp_root / "state"
        self.db_path = self.state_dir / "arkmanager.db"

        self._orig_state_dir = settings.state_dir
        self._orig_db_path = settings.db_path
        self._orig_base_dir = file_manager._custom_base_dir

        settings.state_dir = self.state_dir
        settings.db_path = self.db_path
        db.rebind(self.db_path)
        file_manager.base_dir = self.files_root
        file_manager.reset_jobs()

        self.token = create_session_token(settings.admin_user)
        self.auth_cookies = {SESSION_COOKIE_NAME: self.token}

    def tearDown(self) -> None:
        file_manager.reset_jobs()
        file_manager.base_dir = self._orig_base_dir
        settings.state_dir = self._orig_state_dir
        settings.db_path = self._orig_db_path
        # Restaurar referencia sin crear data/.ark_state/ en disco
        db._db_path = self._orig_db_path
        db._initialized = False
        self._tmp.cleanup()

    def test_auth_401_and_authenticated_200_flows(self) -> None:
        with TestClient(app) as client:
            # 1. Sin auth -> 401 en todos los endpoints nuevos y download
            r_chunk_unauth = client.post(
                "/api/files/upload/chunk",
                data={
                    "path": "",
                    "upload_id": "unauth_id_001",
                    "filename": "a.bin",
                    "chunk_index": "0",
                    "total_chunks": "1",
                    "total_size": "3",
                    "chunk_offset": "0",
                },
                files={"file": ("a.bin", b"abc", "application/octet-stream")},
            )
            self.assertEqual(r_chunk_unauth.status_code, 401)

            r_cancel_unauth = client.delete("/api/files/upload/chunk", params={"path": "", "upload_id": "unauth_id_001"})
            self.assertEqual(r_cancel_unauth.status_code, 401)

            r_jobs_unauth = client.get("/api/files/jobs/status")
            self.assertEqual(r_jobs_unauth.status_code, 401)

            r_dl_unauth = client.get("/api/files/download", params={"path": "folder"})
            self.assertEqual(r_dl_unauth.status_code, 401)

            r_bulk_unauth = client.post("/api/files/bulk-compress", json={"paths": ["a.txt"]})
            self.assertEqual(r_bulk_unauth.status_code, 401)

            # 2. Autenticado: subida multi-chunk por HTTP
            client.cookies.set(SESSION_COOKIE_NAME, self.token)
            payload = b"0123456789" * 100
            expected_sha = hashlib.sha256(payload).hexdigest()
            parts = [payload[:400], payload[400:800], payload[800:]]
            offsets = [0, 400, 800]
            for idx, (piece, off) in enumerate(zip(parts, offsets)):
                r = client.post(
                    "/api/files/upload/chunk",
                    data={
                        "path": "",
                        "upload_id": "http_upload_001",
                        "filename": "stream.dat",
                        "chunk_index": str(idx),
                        "total_chunks": "3",
                        "total_size": str(len(payload)),
                        "chunk_offset": str(off),
                    },
                    files={"file": ("stream.dat", piece, "application/octet-stream")},
                )
                self.assertEqual(r.status_code, 200, r.text)
                body = r.json()
                if idx == 2:
                    self.assertTrue(body["completed"])
                    self.assertEqual(body["status"], "completed")

            self.assertEqual(
                hashlib.sha256((self.files_root / "stream.dat").read_bytes()).hexdigest(),
                expected_sha,
            )

            # 3. Autenticado: jobs/status aislado por X-Ark-Instance
            folder = self.files_root / "dl_dir"
            folder.mkdir()
            (folder / "hello.txt").write_text("hola mundo", encoding="utf-8")
            (folder / "arkmanager.db").write_bytes(b"NO_LEAK")

            r_start = client.post(
                "/api/files/compress",
                json={"path": "dl_dir", "background": True},
                headers={"X-Ark-Instance": "node_alpha"},
            )
            self.assertEqual(r_start.status_code, 200, r_start.text)
            self.assertEqual(r_start.json()["instance_id"], "node_alpha")

            # Esperar a que termine el trabajo en node_alpha
            status_alpha = _wait_job_done(file_manager, "node_alpha")
            self.assertEqual(status_alpha["status"], "completed")

            r_st_alpha = client.get("/api/files/jobs/status", headers={"X-Ark-Instance": "node_alpha"})
            self.assertEqual(r_st_alpha.status_code, 200)
            self.assertEqual(r_st_alpha.json()["status"], "completed")
            self.assertEqual(r_st_alpha.json()["instance_id"], "node_alpha")

            r_st_main = client.get("/api/files/jobs/status", headers={"X-Ark-Instance": "main"})
            self.assertEqual(r_st_main.status_code, 200)
            self.assertEqual(r_st_main.json()["status"], "idle")

            # 4. Autenticado: descarga .zip de carpeta con Content-Disposition: attachment
            r_dl = client.get("/api/files/download", params={"path": "dl_dir"})
            self.assertEqual(r_dl.status_code, 200)
            self.assertIn("attachment", r_dl.headers.get("content-disposition", "").lower())
            self.assertIn("dl_dir.zip", r_dl.headers.get("content-disposition", ""))
            with zipfile.ZipFile(io.BytesIO(r_dl.content), "r") as zf:
                self.assertIn("hello.txt", zf.namelist())
                self.assertNotIn("arkmanager.db", zf.namelist())
                self.assertEqual(zf.read("hello.txt"), b"hola mundo")

            # 5. GET / autenticado -> 200
            r_home = client.get("/")
            self.assertEqual(r_home.status_code, 200)


if __name__ == "__main__":
    unittest.main()
