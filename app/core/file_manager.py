import os
import re
import secrets
import shutil
import stat
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Tuple
from fastapi import HTTPException, UploadFile

from app.config import settings
from app.core.fs_utils import atomic_write_text
from app.core.instance_context import (
    get_current_instance_id,
    instance_scope,
    run_in_thread_with_context,
    validate_instance_id,
)

# Archivos y directorios internos protegidos del panel / SQLite
PROTECTED_FILES: FrozenSet[str] = frozenset({
    "arkmanager.db",
    "arkmanager.db-wal",
    "arkmanager.db-shm",
    "arkmanager.db-journal",
    "ark_panel_config.json",
    "ark_cluster_instances.json",
    "ark_players.json",
    "activity_logs.json",
    ".env",
    ".ark_state",
})

PROTECTED_DIR_NAMES: FrozenSet[str] = frozenset({
    ".ark_state",
})

UPLOAD_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
UPLOAD_PART_PREFIX = ".ark_upload_"

DEFAULT_CHUNK_SIZE_BYTES = 4 * 1024 * 1024  # 4 MB nominal
MAX_CHUNK_SIZE_BYTES = 8 * 1024 * 1024  # 8 MB máximo por fragmento

DEFAULT_MAX_EXTRACT_FILES = 20_000
DEFAULT_MAX_EXTRACT_BYTES = 20 * 1024 * 1024 * 1024  # 20 GB
DEFAULT_MAX_EXTRACT_RATIO = 100.0
ZIP_RATIO_MIN_UNCOMPRESSED_BYTES = 1024 * 1024  # Aplicar check de ratio a partir de 1 MB

DEFAULT_MAX_DOWNLOAD_ZIP_FILES = 20_000
DEFAULT_MAX_DOWNLOAD_ZIP_BYTES = 4 * 1024 * 1024 * 1024  # 4 GB

ProgressCallback = Callable[[int, int, int, int], None]


def cleanup_temp_file(path: str) -> None:
    """Elimina de forma segura un archivo temporal (usado en BackgroundTask)."""
    try:
        if path and os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


def _merge_ranges(ranges: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    """Fusiona intervalos [start, end) solapados o adyacentes."""
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda r: (r[0], r[1]))
    merged: List[Tuple[int, int]] = [ordered[0]]
    for start, end in ordered[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


class FileManager:
    """
    Gestor de archivos completo y seguro para ARK Server Manager.
    Previene Path Traversal, ZipSlip, ZipBomb, escape por symlinks y acceso a
    archivos protegidos del sistema (PROTECTED_FILES / .ark_state / arkmanager.db).
    Soporta subida fragmentada idempotente (chunk_offset), trabajos en segundo plano
    aislados por instance_id y descarga .zip segura de carpetas.
    """

    PROTECTED_FILES = PROTECTED_FILES
    PROTECTED_DIR_NAMES = PROTECTED_DIR_NAMES

    def __init__(self) -> None:
        self._custom_base_dir: Optional[Path] = None
        self._max_chunk_bytes: int = MAX_CHUNK_SIZE_BYTES
        self._max_extract_files: int = DEFAULT_MAX_EXTRACT_FILES
        self._max_extract_bytes: int = DEFAULT_MAX_EXTRACT_BYTES
        self._max_extract_ratio: float = DEFAULT_MAX_EXTRACT_RATIO
        self._max_download_zip_files: int = DEFAULT_MAX_DOWNLOAD_ZIP_FILES
        self._max_download_zip_bytes: int = DEFAULT_MAX_DOWNLOAD_ZIP_BYTES

        self._uploads_lock = threading.RLock()
        # key: (instance_id, upload_id) -> session dict
        self._upload_sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}

        self._jobs_lock = threading.RLock()
        # key: instance_id -> current/last job dict
        self._jobs: Dict[str, Dict[str, Any]] = {}

    @property
    def base_dir(self) -> Path:
        if self._custom_base_dir is not None:
            return self._custom_base_dir
        return settings.ark_data_dir

    @base_dir.setter
    def base_dir(self, value: Optional[Path]) -> None:
        self._custom_base_dir = Path(value) if value is not None else None

    def _is_subpath(self, path: Path, parent: Path) -> bool:
        try:
            path.resolve().relative_to(parent.resolve())
            return True
        except (ValueError, AttributeError, OSError):
            return False

    def _is_protected_path(self, path: Path) -> bool:
        """Verifica si una ruta corresponde a un archivo/carpeta interna protegida."""
        parts_lower = [p.lower() for p in path.parts]
        if any(p in self.PROTECTED_DIR_NAMES for p in parts_lower):
            return True
        if path.name.lower() in self.PROTECTED_FILES:
            return True

        try:
            resolved = path.resolve()
            resolved_parts = [p.lower() for p in resolved.parts]
            if any(p in self.PROTECTED_DIR_NAMES for p in resolved_parts):
                return True
            if resolved.name.lower() in self.PROTECTED_FILES:
                return True
            state_dir = settings.state_dir.resolve()
            if resolved == state_dir or resolved.is_relative_to(state_dir):
                return True
            db_path = settings.db_path.resolve()
            if resolved == db_path or resolved.name.lower().startswith(db_path.name.lower()):
                if resolved.parent == db_path.parent:
                    return True
        except (OSError, ValueError):
            pass

        return False

    def _allowed_root_for(self, target: Path) -> Path:
        """Determina el directorio raíz permitido al que pertenece una ruta resuelta."""
        resolved = target.resolve()
        if self._is_subpath(resolved, self.base_dir):
            return self.base_dir.resolve()
        if self._is_subpath(resolved, settings.cluster_dir):
            return settings.cluster_dir.resolve()
        if self._is_subpath(resolved, settings.backups_dir):
            return settings.backups_dir.resolve()
        raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal detectado")

    def _to_relative_display(self, target: Path) -> str:
        resolved = target.resolve()
        if self._is_subpath(resolved, self.base_dir):
            rel = str(resolved.relative_to(self.base_dir.resolve())).replace("\\", "/")
            return "" if rel == "." else rel
        if self._is_subpath(resolved, settings.cluster_dir):
            if resolved == settings.cluster_dir.resolve():
                return "clusters"
            return "clusters/" + str(resolved.relative_to(settings.cluster_dir.resolve())).replace("\\", "/")
        if self._is_subpath(resolved, settings.backups_dir):
            if resolved == settings.backups_dir.resolve():
                return "backups"
            return "backups/" + str(resolved.relative_to(settings.backups_dir.resolve())).replace("\\", "/")
        return target.name

    def _resolve_safe_path(self, relative_path: str = "", *, allow_protected: bool = False) -> Path:
        raw = str(relative_path or "")
        if "\x00" in raw:
            raise HTTPException(status_code=400, detail="Ruta inválida")

        clean_rel = raw.replace("\\", "/").strip("/")
        # Rechazar rutas absolutas estilo Windows (ej. C:/...) o segmentos traversal explícitos
        if ":" in clean_rel.split("/")[0] if clean_rel else False:
            raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal detectado")

        # Acceso transparente a carpetas especiales compartidas: clusters y backups
        if clean_rel == "clusters" or clean_rel.startswith("clusters/"):
            sub_rel = clean_rel[len("clusters"):].lstrip("/")
            raw_target = settings.cluster_dir / sub_rel
            target = raw_target.resolve()
            if not self._is_subpath(target, settings.cluster_dir):
                raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal detectado")
            if not allow_protected and (self._is_protected_path(raw_target) or self._is_protected_path(target)):
                raise HTTPException(status_code=403, detail="Acceso denegado: Archivo protegido del sistema")
            return target

        if clean_rel == "backups" or clean_rel.startswith("backups/"):
            sub_rel = clean_rel[len("backups"):].lstrip("/")
            raw_target = settings.backups_dir / sub_rel
            target = raw_target.resolve()
            if not self._is_subpath(target, settings.backups_dir):
                raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal detectado")
            if not allow_protected and (self._is_protected_path(raw_target) or self._is_protected_path(target)):
                raise HTTPException(status_code=403, detail="Acceso denegado: Archivo protegido del sistema")
            return target

        raw_target = self.base_dir / clean_rel
        target = raw_target.resolve()
        if not self._is_subpath(target, self.base_dir):
            raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal detectado")
        if not allow_protected and (self._is_protected_path(raw_target) or self._is_protected_path(target)):
            raise HTTPException(status_code=403, detail="Acceso denegado: Archivo protegido del sistema")
        return target

    def _validate_upload_id(self, upload_id: str) -> str:
        clean = (upload_id or "").strip()
        if not clean or not UPLOAD_ID_PATTERN.fullmatch(clean):
            raise HTTPException(
                status_code=400,
                detail="upload_id inválido: debe coincidir con ^[A-Za-z0-9_-]{8,64}$",
            )
        return clean

    def _sanitize_upload_filename(self, raw_name: Optional[str]) -> str:
        if not raw_name or "\x00" in raw_name:
            raise HTTPException(status_code=400, detail="Nombre de archivo inválido")
        normalized = str(raw_name).replace("\\", "/")
        if "/" in normalized or ".." in normalized:
            # Extraer solo el nombre base pero rechazar intentos explícitos de traversal
            if ".." in normalized.split("/"):
                raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal en nombre de archivo")
        raw_base = Path(normalized).name
        if raw_base.lower() in self.PROTECTED_FILES or raw_base.lower() in self.PROTECTED_DIR_NAMES:
            raise HTTPException(status_code=403, detail="Acceso denegado: No se puede sobrescribir un archivo protegido")
        safe_name = re.sub(r"[^\w.\-]", "_", raw_base).lstrip(".")
        if not safe_name:
            safe_name = "upload"
        if safe_name.lower() in self.PROTECTED_FILES or safe_name.lower() in self.PROTECTED_DIR_NAMES:
            raise HTTPException(status_code=403, detail="Acceso denegado: No se puede sobrescribir un archivo protegido")
        return safe_name

    # Operaciones básicas de archivos
    def list_directory(self, relative_path: str = "") -> Dict[str, Any]:
        target_dir = self._resolve_safe_path(relative_path)
        if not target_dir.exists() or not target_dir.is_dir():
            target_dir.mkdir(parents=True, exist_ok=True)

        items: List[Dict[str, Any]] = []
        try:
            for entry in os.scandir(target_dir):
                name_low = entry.name.lower()
                if name_low in self.PROTECTED_FILES or name_low in self.PROTECTED_DIR_NAMES:
                    continue
                if entry.name.startswith(UPLOAD_PART_PREFIX):
                    continue
                try:
                    st = entry.stat()
                except OSError:
                    continue
                items.append({
                    "name": entry.name,
                    "is_dir": entry.is_dir(),
                    "size": st.st_size if entry.is_file() else 0,
                    "modified": int(st.st_mtime),
                    "extension": entry.name.split(".")[-1].lower() if "." in entry.name and not entry.is_dir() else "",
                })
        except PermissionError:
            raise HTTPException(status_code=403, detail="Permiso denegado")

        # Agregar accesos directos virtuales en la raíz si existen
        clean_rel = (relative_path or "").replace("\\", "/").strip("/")
        if not clean_rel:
            existing_names = {i["name"] for i in items}
            if "clusters" not in existing_names and settings.cluster_dir.exists():
                try:
                    mtime = int(settings.cluster_dir.stat().st_mtime)
                except Exception:
                    mtime = int(time.time())
                items.append({
                    "name": "clusters",
                    "is_dir": True,
                    "size": 0,
                    "modified": mtime,
                    "extension": "",
                })
            if "backups" not in existing_names and settings.backups_dir.exists():
                try:
                    mtime = int(settings.backups_dir.stat().st_mtime)
                except Exception:
                    mtime = int(time.time())
                items.append({
                    "name": "backups",
                    "is_dir": True,
                    "size": 0,
                    "modified": mtime,
                    "extension": "",
                })

        items.sort(key=lambda x: (not x["is_dir"], x["name"].lower()))
        rel_str = self._to_relative_display(target_dir)

        return {
            "current_path": rel_str,
            "items": items,
        }

    def read_file(self, relative_path: str) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if not target.exists() or not target.is_file():
            raise HTTPException(status_code=404, detail="Archivo no encontrado")

        if target.stat().st_size > 10 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Archivo demasiado grande para el editor web (>10MB)")

        try:
            with open(target, "r", encoding="utf-8", errors="replace") as f:
                content = f.read()
            return {
                "path": relative_path,
                "content": content,
                "size": target.stat().st_size,
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error al leer archivo: {str(e)}")

    def write_file(self, relative_path: str, content: str) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, content)
            return {"status": "saved", "path": relative_path, "size": len(content)}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error al escribir archivo: {str(e)}")

    def create_file(self, relative_path: str) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if target.exists():
            raise HTTPException(status_code=400, detail="El archivo ya existe")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, "")
            return {"status": "created", "path": relative_path}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error al crear archivo: {str(e)}")

    def create_folder(self, relative_path: str) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if target.exists():
            raise HTTPException(status_code=400, detail="La carpeta ya existe")
        try:
            target.mkdir(parents=True, exist_ok=True)
            return {"status": "created", "path": relative_path}
        except HTTPException:
            raise
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error al crear carpeta: {str(e)}")

    def delete_item(self, relative_path: str) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado")

        if target.resolve() in (
            self.base_dir.resolve(),
            settings.cluster_dir.resolve(),
            settings.backups_dir.resolve(),
        ):
            raise HTTPException(status_code=400, detail="No se puede eliminar la raíz del servidor")

        try:
            if target.is_dir():
                shutil.rmtree(target)
            else:
                target.unlink()
            return {"status": "deleted", "path": relative_path}
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Error al eliminar: {str(e)}")

    async def save_upload(self, relative_dir: str, file: UploadFile) -> Dict[str, Any]:
        target_dir = self._resolve_safe_path(relative_dir)
        if not target_dir.is_dir():
            raise HTTPException(status_code=400, detail="La ruta de destino no es un directorio")

        safe_name = self._sanitize_upload_filename(file.filename or "upload")
        dest_file = target_dir / safe_name
        if self._is_protected_path(dest_file):
            await file.close()
            raise HTTPException(status_code=403, detail="Acceso denegado: No se puede sobrescribir un archivo protegido")

        try:
            quota_bytes = settings.disk_quota_bytes
            used_before = settings.get_app_disk_usage_bytes() if quota_bytes > 0 else 0
            written = 0
            with open(dest_file, "wb") as f:
                while True:
                    block = await file.read(256 * 1024)
                    if not block:
                        break
                    written += len(block)
                    if quota_bytes > 0 and (used_before + written) > quota_bytes:
                        f.close()
                        try:
                            dest_file.unlink(missing_ok=True)
                        except OSError:
                            pass
                        raise HTTPException(
                            status_code=507,
                            detail=f"Cuota de disco excedida (límite DISK_QUOTA_GB={settings.disk_quota_gb} GB).",
                        )
                    f.write(block)
            return {
                "status": "uploaded",
                "filename": safe_name,
                "size": dest_file.stat().st_size,
            }
        finally:
            await file.close()

    # Subida fragmentada idempotente (nominal 4 MB, máximo 8 MB)
    async def save_upload_chunk(
        self,
        relative_dir: str,
        upload_id: str,
        filename: str,
        chunk_index: int,
        total_chunks: int,
        total_size: int,
        file: UploadFile,
        chunk_offset: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Recibe un fragmento de archivo con escritura idempotente por chunk_offset.

        - Valida upload_id, ruta destino, filename, PROTECTED_FILES, offset y tamaño máximo.
        - Escribe en archivo temporal `.part` posicionando exactamente con `seek(chunk_offset)`,
          de modo que reintentar un fragmento ya enviado no duplica bytes ni corrompe el archivo.
        - Al completarse todos los bytes esperados, confirma atómicamente con `os.replace`.
        """
        try:
            clean_id = self._validate_upload_id(upload_id)

            if total_chunks < 1 or chunk_index < 0 or chunk_index >= total_chunks:
                raise HTTPException(status_code=400, detail="Índice de fragmento inválido")

            if total_size < 0:
                raise HTTPException(status_code=400, detail="total_size inválido")

            if chunk_offset is None:
                chunk_offset = chunk_index * DEFAULT_CHUNK_SIZE_BYTES

            if chunk_offset < 0:
                raise HTTPException(status_code=400, detail="chunk_offset no puede ser negativo")

            if total_size > 0 and chunk_offset > total_size:
                raise HTTPException(status_code=400, detail="chunk_offset fuera de rango respecto a total_size")

            target_dir = self._resolve_safe_path(relative_dir)
            if not target_dir.exists() or not target_dir.is_dir():
                raise HTTPException(status_code=404, detail="La carpeta de destino no existe")

            safe_name = self._sanitize_upload_filename(filename)
            dest_file = (target_dir / safe_name).resolve()
            allowed_root = self._allowed_root_for(target_dir)
            if not self._is_subpath(dest_file, allowed_root):
                raise HTTPException(status_code=403, detail="Acceso denegado: Path traversal detectado")
            if self._is_protected_path(target_dir / safe_name) or self._is_protected_path(dest_file):
                raise HTTPException(
                    status_code=403,
                    detail="Acceso denegado: No se puede sobrescribir un archivo protegido",
                )

            # Leer fragmento respetando límite máximo (evita DoS por chunk gigante)
            max_bytes = self._max_chunk_bytes
            buf = bytearray()
            while True:
                piece = await file.read(256 * 1024)
                if not piece:
                    break
                buf.extend(piece)
                if len(buf) > max_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"Fragmento demasiado grande (máximo {max_bytes // (1024 * 1024)} MB)",
                    )

            chunk_data = bytes(buf)
            chunk_len = len(chunk_data)

            # Validar cuota de disco DISK_QUOTA_GB (507 Insufficient Storage)
            if settings.disk_quota_bytes > 0:
                projected = total_size if (chunk_index == 0 and total_size > 0) else chunk_len
                ok_quota, _used_b, _quota_b = settings.check_disk_quota(projected)
                if not ok_quota:
                    raise HTTPException(
                        status_code=507,
                        detail=f"Cuota de disco excedida (límite DISK_QUOTA_GB={settings.disk_quota_gb} GB).",
                    )

            if total_size > 0 and (chunk_offset + chunk_len) > total_size:
                raise HTTPException(
                    status_code=400,
                    detail="El fragmento excede total_size a partir de chunk_offset",
                )

            inst_id = get_current_instance_id()
            session_key = (inst_id, clean_id)
            part_file = target_dir / f"{UPLOAD_PART_PREFIX}{inst_id}_{clean_id}.part"

            with self._uploads_lock:
                session = self._upload_sessions.get(session_key)
                if session is None:
                    session = {
                        "part_file": part_file,
                        "dest_file": dest_file,
                        "filename": safe_name,
                        "total_size": int(total_size),
                        "total_chunks": int(total_chunks),
                        "ranges": [],
                        "chunks_seen": set(),
                        "created_at": time.time(),
                        "updated_at": time.time(),
                    }
                    self._upload_sessions[session_key] = session
                    # Garantizar archivo .part limpio en sesión nueva
                    if part_file.exists():
                        part_file.unlink(missing_ok=True)
                else:
                    # Validar coherencia de destino y tamaño en reintentos/fragmentos sucesivos
                    if session["dest_file"] != dest_file or session["total_size"] != int(total_size):
                        raise HTTPException(
                            status_code=409,
                            detail="Inconsistencia de metadatos para este upload_id",
                        )

                # Escritura idempotente posicionada con seek(chunk_offset)
                if not part_file.exists():
                    with open(part_file, "wb") as f:
                        if total_size > 0:
                            f.truncate(total_size)

                with open(part_file, "r+b") as f:
                    f.seek(chunk_offset)
                    if chunk_len > 0:
                        f.write(chunk_data)
                    f.flush()

                if chunk_len > 0:
                    session["ranges"] = _merge_ranges(
                        list(session["ranges"]) + [(chunk_offset, chunk_offset + chunk_len)]
                    )
                session["chunks_seen"].add(int(chunk_index))
                session["updated_at"] = time.time()

                bytes_received = sum(end - start for start, end in session["ranges"])
                is_complete = False
                if total_size == 0:
                    is_complete = (len(session["chunks_seen"]) >= total_chunks) or (chunk_index == total_chunks - 1)
                else:
                    is_complete = session["ranges"] == [(0, int(total_size))]

                if is_complete:
                    # Ajuste defensivo de longitud exacta y movimiento atómico al destino
                    if total_size > 0 and part_file.stat().st_size != total_size:
                        with open(part_file, "r+b") as f:
                            f.truncate(total_size)
                    final_size = part_file.stat().st_size
                    os.replace(part_file, dest_file)
                    self._upload_sessions.pop(session_key, None)
                    rel_dest = self._to_relative_display(dest_file)
                    return {
                        "status": "completed",
                        "completed": True,
                        "upload_id": clean_id,
                        "filename": safe_name,
                        "path": rel_dest,
                        "size": final_size,
                        "chunk_index": chunk_index,
                        "total_chunks": total_chunks,
                        "chunk_offset": chunk_offset,
                        "received": chunk_len,
                        "bytes_received": final_size,
                        "total_size": int(total_size),
                    }

                return {
                    "status": "chunk_ok",
                    "completed": False,
                    "upload_id": clean_id,
                    "filename": safe_name,
                    "chunk_index": chunk_index,
                    "total_chunks": total_chunks,
                    "chunk_offset": chunk_offset,
                    "received": chunk_len,
                    "bytes_received": bytes_received,
                    "total_size": int(total_size),
                }
        finally:
            await file.close()

    def cancel_upload_chunk(self, relative_dir: str, upload_id: str) -> Dict[str, Any]:
        """Cancela y limpia el archivo temporal `.part` de una subida fragmentada."""
        clean_id = self._validate_upload_id(upload_id)
        target_dir = self._resolve_safe_path(relative_dir)
        inst_id = get_current_instance_id()
        session_key = (inst_id, clean_id)
        part_file = target_dir / f"{UPLOAD_PART_PREFIX}{inst_id}_{clean_id}.part"

        with self._uploads_lock:
            session = self._upload_sessions.pop(session_key, None)
            if session and isinstance(session.get("part_file"), Path):
                session["part_file"].unlink(missing_ok=True)
            if part_file.exists():
                part_file.unlink(missing_ok=True)

        return {"status": "cancelled", "upload_id": clean_id}

    # Extracción ZIP segura (ZipSlip, ZipBomb, symlinks y PROTECTED_FILES)
    def _is_zip_symlink(self, info: zipfile.ZipInfo) -> bool:
        mode = (info.external_attr >> 16) & 0o170000
        return mode == stat.S_IFLNK

    def extract_zip(
        self,
        relative_zip_path: str,
        target_relative_dir: str = "",
        progress_callback: Optional[ProgressCallback] = None,
        *,
        max_files: Optional[int] = None,
        max_bytes: Optional[int] = None,
        max_ratio: Optional[float] = None,
    ) -> Dict[str, Any]:
        zip_path = self._resolve_safe_path(relative_zip_path)
        dest_dir = self._resolve_safe_path(target_relative_dir)

        if not zip_path.exists() or not zip_path.is_file() or not zipfile.is_zipfile(zip_path):
            raise HTTPException(status_code=400, detail="Archivo ZIP inválido o corrupto")

        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_resolved = dest_dir.resolve()

        lim_files = int(max_files if max_files is not None else self._max_extract_files)
        lim_bytes = int(max_bytes if max_bytes is not None else self._max_extract_bytes)
        lim_ratio = float(max_ratio if max_ratio is not None else self._max_extract_ratio)

        try:
            with zipfile.ZipFile(zip_path, "r") as zf:
                infos = zf.infolist()
                if len(infos) > lim_files:
                    raise HTTPException(
                        status_code=400,
                        detail=f"ZipBomb detectado: el archivo excede el máximo de {lim_files} entradas",
                    )

                declared_total = 0
                validated_entries: List[Tuple[zipfile.ZipInfo, Path]] = []

                for info in infos:
                    raw_member = info.filename or ""
                    norm_member = raw_member.replace("\\", "/")

                    # 1. Symlink dentro del ZIP
                    if self._is_zip_symlink(info):
                        raise HTTPException(
                            status_code=400,
                            detail="El ZIP contiene enlaces simbólicos no permitidos",
                        )

                    # 2. ZipSlip (rutas absolutas, unidades Windows o '..')
                    if (
                        not norm_member
                        or norm_member.startswith("/")
                        or ":" in norm_member.split("/")[0]
                        or ".." in norm_member.split("/")
                    ):
                        raise HTTPException(
                            status_code=400,
                            detail="El ZIP contiene rutas inseguras (ZipSlip)",
                        )

                    member_target = (dest_resolved / norm_member).resolve()
                    if not member_target.is_relative_to(dest_resolved):
                        raise HTTPException(
                            status_code=400,
                            detail="El ZIP contiene rutas inseguras (ZipSlip)",
                        )

                    # 3. Archivos protegidos del sistema
                    if self._is_protected_path(dest_resolved / norm_member) or self._is_protected_path(member_target):
                        raise HTTPException(
                            status_code=403,
                            detail="El ZIP intenta escribir en archivos protegidos del sistema",
                        )

                    # 4. ZipBomb declarado (tamaño total y ratio de compresión)
                    entry_size = max(0, int(info.file_size or 0))
                    comp_size = max(0, int(info.compress_size or 0))
                    declared_total += entry_size
                    if declared_total > lim_bytes:
                        raise HTTPException(
                            status_code=400,
                            detail="ZipBomb detectado: tamaño descomprimido excede el límite permitido",
                        )
                    if entry_size >= ZIP_RATIO_MIN_UNCOMPRESSED_BYTES and comp_size > 0:
                        if (entry_size / comp_size) > lim_ratio:
                            raise HTTPException(
                                status_code=400,
                                detail="ZipBomb detectado: relación de compresión sospechosa",
                            )

                    validated_entries.append((info, member_target))

                # Extracción segura en streaming verificando bytes reales escritos
                total_files = sum(1 for info, _ in validated_entries if not info.is_dir())
                processed_files = 0
                bytes_extracted = 0

                for info, member_target in validated_entries:
                    if info.is_dir():
                        member_target.mkdir(parents=True, exist_ok=True)
                        continue

                    member_target.parent.mkdir(parents=True, exist_ok=True)
                    # Verificar que ningún directorio padre sea un symlink que escape
                    if member_target.is_symlink() or not member_target.parent.resolve().is_relative_to(dest_resolved):
                        raise HTTPException(
                            status_code=400,
                            detail="El ZIP intenta escribir a través de un enlace simbólico inseguro",
                        )

                    comp_size = max(0, int(info.compress_size or 0))
                    entry_written = 0
                    try:
                        with zf.open(info, "r") as src, open(member_target, "wb") as dst:
                            while True:
                                chunk = src.read(64 * 1024)
                                if not chunk:
                                    break
                                entry_written += len(chunk)
                                bytes_extracted += len(chunk)
                                if bytes_extracted > lim_bytes:
                                    raise HTTPException(
                                        status_code=400,
                                        detail="ZipBomb detectado durante la extracción: tamaño excedido",
                                    )
                                if (
                                    entry_written >= ZIP_RATIO_MIN_UNCOMPRESSED_BYTES
                                    and comp_size > 0
                                    and (entry_written / comp_size) > lim_ratio
                                ):
                                    raise HTTPException(
                                        status_code=400,
                                        detail="ZipBomb detectado durante la extracción: ratio excesivo",
                                    )
                                dst.write(chunk)
                    except HTTPException:
                        member_target.unlink(missing_ok=True)
                        raise

                    processed_files += 1
                    if progress_callback:
                        progress_callback(processed_files, max(1, total_files), bytes_extracted, max(1, declared_total))
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="Archivo ZIP inválido o corrupto")

        return {"status": "extracted", "path": relative_zip_path, "files_extracted": processed_files}

    # Renombrar, duplicar, comprimir y compresión masiva
    def rename_item(self, relative_path: str, new_name: str) -> Dict[str, Any]:
        raw_name = (new_name or "").strip()
        if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
            raise HTTPException(status_code=400, detail="Nombre inválido o caracteres no permitidos")
        clean_new = Path(raw_name).name

        target = self._resolve_safe_path(relative_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado")

        allowed_root = self._allowed_root_for(target)
        if target.resolve() == allowed_root:
            raise HTTPException(status_code=400, detail="No se puede renombrar el directorio raíz")

        dest = target.parent / clean_new
        if not self._is_subpath(dest, allowed_root) or self._is_protected_path(dest):
            raise HTTPException(status_code=403, detail="Ruta de destino no válida")

        if dest.exists():
            raise HTTPException(status_code=400, detail=f"Ya existe un elemento llamado '{clean_new}'")

        target.rename(dest)
        rel_dest = self._to_relative_display(dest)
        return {"status": "renamed", "old_path": relative_path, "new_path": rel_dest, "name": clean_new}

    def duplicate_item(self, relative_path: str) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado")

        if target.is_symlink():
            raise HTTPException(status_code=400, detail="No se permiten enlaces simbólicos")

        allowed_root = self._allowed_root_for(target)
        if target.resolve() == allowed_root:
            raise HTTPException(status_code=400, detail="No se puede duplicar el directorio raíz")

        parent = target.parent
        if target.is_file():
            stem = target.stem
            suffix = target.suffix
            candidate = f"{stem}.copy{suffix}"
            idx = 1
            while (parent / candidate).exists():
                candidate = f"{stem}.copy_{idx}{suffix}"
                idx += 1
            dest = parent / candidate
            shutil.copy2(target, dest)
        else:
            name = target.name
            candidate = f"{name}.copy"
            idx = 1
            while (parent / candidate).exists():
                candidate = f"{name}.copy_{idx}"
                idx += 1
            dest = parent / candidate

            def _ignore_unsafe(dir_path: str, names: List[str]) -> List[str]:
                ignored: List[str] = []
                for n in names:
                    p = Path(dir_path) / n
                    if p.is_symlink() or self._is_protected_path(p) or n.startswith(UPLOAD_PART_PREFIX):
                        ignored.append(n)
                return ignored

            shutil.copytree(target, dest, ignore=_ignore_unsafe)

        rel_dest = self._to_relative_display(dest)
        return {"status": "duplicated", "old_path": relative_path, "new_path": rel_dest, "new_name": dest.name}

    def _collect_safe_zip_entries(
        self,
        target: Path,
        allowed_root: Path,
        arc_base: Path,
    ) -> List[Tuple[Path, str, int]]:
        entries: List[Tuple[Path, str, int]] = []
        if target.is_symlink() or self._is_protected_path(target):
            return entries

        if target.is_file():
            resolved = target.resolve()
            if resolved.is_relative_to(allowed_root) and not self._is_protected_path(resolved):
                try:
                    sz = resolved.stat().st_size
                except OSError:
                    sz = 0
                arcname = str(target.relative_to(arc_base)).replace("\\", "/")
                entries.append((resolved, arcname, sz))
            return entries

        for root, dirs, files in os.walk(target, followlinks=False):
            cur_dir = Path(root)
            safe_dirs: List[str] = []
            for d in dirs:
                d_path = cur_dir / d
                if d_path.is_symlink() or self._is_protected_path(d_path):
                    continue
                try:
                    if not d_path.resolve().is_relative_to(allowed_root):
                        continue
                except OSError:
                    continue
                safe_dirs.append(d)
            dirs[:] = safe_dirs

            for fname in files:
                if fname.startswith(UPLOAD_PART_PREFIX):
                    continue
                f_path = cur_dir / fname
                if f_path.is_symlink() or self._is_protected_path(f_path):
                    continue
                try:
                    resolved = f_path.resolve()
                    if not resolved.is_relative_to(allowed_root) or not resolved.is_file():
                        continue
                    if self._is_protected_path(resolved):
                        continue
                    sz = resolved.stat().st_size
                except OSError:
                    continue
                arcname = str(f_path.relative_to(arc_base)).replace("\\", "/")
                entries.append((resolved, arcname, sz))

        return entries

    def compress_item(
        self,
        relative_path: str,
        progress_callback: Optional[ProgressCallback] = None,
    ) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado")

        if target.is_symlink():
            raise HTTPException(status_code=400, detail="No se permiten enlaces simbólicos")

        allowed_root = self._allowed_root_for(target)
        if target.resolve() == allowed_root:
            raise HTTPException(status_code=400, detail="No se puede comprimir el directorio raíz")

        parent = target.parent
        zip_name = f"{target.name}.zip"
        zip_path = parent / zip_name
        idx = 1
        while zip_path.exists():
            zip_name = f"{target.name}_{idx}.zip"
            zip_path = parent / zip_name
            idx += 1

        entries = self._collect_safe_zip_entries(target, allowed_root, parent)
        total_files = len(entries)
        total_bytes = sum(sz for _, _, sz in entries)
        processed = 0
        bytes_done = 0

        try:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fpath, arcname, sz in entries:
                    zf.write(fpath, arcname=arcname)
                    processed += 1
                    bytes_done += sz
                    if progress_callback:
                        progress_callback(processed, max(1, total_files), bytes_done, max(1, total_bytes))
        except Exception as e:
            zip_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"Error al comprimir: {str(e)}")

        rel_dest = self._to_relative_display(zip_path)
        return {
            "status": "compressed",
            "path": rel_dest,
            "filename": zip_name,
            "archive_name": zip_name,
            "files_compressed": processed,
        }

    def bulk_compress(
        self,
        paths: List[str],
        target_dir: str = "",
        archive_name: str = "",
        progress_callback: Optional[ProgressCallback] = None,
    ) -> Dict[str, Any]:
        if not paths:
            raise HTTPException(status_code=400, detail="Debes indicar al menos una ruta para comprimir")

        dest_dir = self._resolve_safe_path(target_dir)
        if not dest_dir.exists() or not dest_dir.is_dir():
            raise HTTPException(status_code=404, detail="La carpeta de destino no existe")

        raw_name = (archive_name or "").strip()
        if not raw_name:
            raw_name = f"archive_{int(time.time())}.zip"
        if "/" in raw_name or "\\" in raw_name or ".." in raw_name:
            raise HTTPException(status_code=400, detail="Nombre de archivo ZIP inválido")
        safe_archive = self._sanitize_upload_filename(raw_name)
        if not safe_archive.lower().endswith(".zip"):
            safe_archive += ".zip"

        zip_path = dest_dir / safe_archive
        if self._is_protected_path(zip_path):
            raise HTTPException(status_code=403, detail="Nombre de archivo protegido no permitido")

        idx = 1
        stem = zip_path.stem
        while zip_path.exists():
            safe_archive = f"{stem}_{idx}.zip"
            zip_path = dest_dir / safe_archive
            idx += 1

        entries: List[Tuple[Path, str, int]] = []
        seen_arcs = set()
        for rel in paths:
            target = self._resolve_safe_path(rel)
            if not target.exists() or target.is_symlink():
                continue
            allowed_root = self._allowed_root_for(target)
            if target.resolve() == allowed_root:
                continue
            for fpath, arcname, sz in self._collect_safe_zip_entries(target, allowed_root, target.parent):
                if arcname not in seen_arcs:
                    seen_arcs.add(arcname)
                    entries.append((fpath, arcname, sz))

        total_files = len(entries)
        total_bytes = sum(sz for _, _, sz in entries)
        processed = 0
        bytes_done = 0

        try:
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
                for fpath, arcname, sz in entries:
                    zf.write(fpath, arcname=arcname)
                    processed += 1
                    bytes_done += sz
                    if progress_callback:
                        progress_callback(processed, max(1, total_files), bytes_done, max(1, total_bytes))
        except Exception as e:
            zip_path.unlink(missing_ok=True)
            raise HTTPException(status_code=500, detail=f"Error al comprimir: {str(e)}")

        rel_dest = self._to_relative_display(zip_path)
        return {
            "status": "compressed",
            "path": rel_dest,
            "filename": safe_archive,
            "archive_name": safe_archive,
            "files_compressed": processed,
        }

    # Descarga .zip segura de carpetas (en archivo temporal fuera del root)
    def create_folder_download_zip(
        self,
        relative_path: str,
        *,
        max_files: Optional[int] = None,
        max_bytes: Optional[int] = None,
    ) -> Tuple[str, str]:
        """Empaqueta una carpeta en un .zip temporal fuera del root servido.

        Excluye PROTECTED_FILES, .ark_state, arkmanager.db*, archivos .part y
        cualquier symlink (directorio o archivo) que apunte dentro o fuera del root.
        Aplica límites anti-DoS/ZipBomb en cantidad de archivos y tamaño total.
        """
        folder_path = self._resolve_safe_path(relative_path)
        if not folder_path.exists() or not folder_path.is_dir():
            raise HTTPException(status_code=404, detail="Carpeta no encontrada")

        root_resolved = folder_path.resolve()
        allowed_root = self._allowed_root_for(folder_path)
        lim_files = int(max_files if max_files is not None else self._max_download_zip_files)
        lim_bytes = int(max_bytes if max_bytes is not None else self._max_download_zip_bytes)

        fd, tmp_zip_path = tempfile.mkstemp(prefix="ark_folder_dl_", suffix=".zip")
        os.close(fd)

        file_count = 0
        total_bytes = 0

        try:
            with zipfile.ZipFile(tmp_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
                    cur_dir = Path(dirpath)
                    safe_dirs: List[str] = []
                    for d in dirnames:
                        d_path = cur_dir / d
                        if d_path.is_symlink() or self._is_protected_path(d_path):
                            continue
                        try:
                            d_res = d_path.resolve()
                            if not d_res.is_relative_to(root_resolved) or not d_res.is_relative_to(allowed_root):
                                continue
                        except OSError:
                            continue
                        safe_dirs.append(d)
                    dirnames[:] = safe_dirs

                    rel_dir = cur_dir.relative_to(root_resolved)
                    if not filenames and not dirnames and rel_dir != Path("."):
                        zf.writestr(f"{rel_dir.as_posix().rstrip('/')}/", b"")

                    for fname in filenames:
                        if fname.startswith(UPLOAD_PART_PREFIX):
                            continue
                        fpath = cur_dir / fname
                        if fpath.is_symlink() or self._is_protected_path(fpath):
                            continue
                        try:
                            resolved_file = fpath.resolve()
                            if (
                                not resolved_file.is_relative_to(root_resolved)
                                or not resolved_file.is_relative_to(allowed_root)
                                or not resolved_file.is_file()
                                or self._is_protected_path(resolved_file)
                            ):
                                continue
                            fsize = resolved_file.stat().st_size
                        except OSError:
                            continue

                        file_count += 1
                        total_bytes += fsize
                        if file_count > lim_files:
                            raise HTTPException(
                                status_code=413,
                                detail=f"La carpeta excede el límite máximo de {lim_files} archivos para descarga ZIP",
                            )
                        if total_bytes > lim_bytes:
                            raise HTTPException(
                                status_code=413,
                                detail="La carpeta excede el tamaño máximo permitido para descarga ZIP",
                            )

                        arcname = (rel_dir / fname).as_posix()
                        zf.write(str(resolved_file), arcname=arcname)

            safe_folder_name = re.sub(r"[^\w.\-]", "_", folder_path.name or "ark-server").lstrip(".") or "ark-server"
            return tmp_zip_path, f"{safe_folder_name}.zip"
        except Exception:
            cleanup_temp_file(tmp_zip_path)
            raise

    # Trabajos en segundo plano aislados por instance_id (RLock + ContextVar)
    def _empty_job_state(self, instance_id: str) -> Dict[str, Any]:
        return {
            "instance_id": instance_id,
            "job_id": None,
            "is_running": False,
            "status": "idle",
            "stage": "idle",
            "action": None,
            "op": None,
            "target": "",
            "percent": 0,
            "processed": 0,
            "total": 0,
            "bytes_done": 0,
            "total_bytes": 0,
            "eta_seconds": None,
            "started_at": None,
            "updated_at": None,
            "finished_at": None,
            "result": None,
            "error": None,
        }

    def get_job_status(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        inst_id = validate_instance_id(instance_id) if instance_id is not None else get_current_instance_id()
        with self._jobs_lock:
            state = self._jobs.get(inst_id)
            if not state:
                return self._empty_job_state(inst_id)
            return dict(state)

    def _update_job(self, instance_id: str, **updates: Any) -> Dict[str, Any]:
        with self._jobs_lock:
            cur = dict(self._jobs.get(instance_id) or self._empty_job_state(instance_id))
            cur.update(updates)
            cur["updated_at"] = time.time()
            self._jobs[instance_id] = cur
            return dict(cur)

    def start_background_job(
        self,
        action: str,
        target: str,
        worker_fn: Callable[[ProgressCallback], Dict[str, Any]],
        *,
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Lanza un trabajo de archivo en un hilo preservando instance_id en ContextVar."""
        inst_id = validate_instance_id(instance_id) if instance_id is not None else get_current_instance_id()
        now = time.time()
        job_id = f"fjob_{secrets.token_hex(6)}"

        with self._jobs_lock:
            existing = self._jobs.get(inst_id)
            if existing and existing.get("is_running"):
                raise HTTPException(
                    status_code=409,
                    detail="Ya hay una operación de archivos en curso para esta instancia.",
                )
            self._jobs[inst_id] = {
                "instance_id": inst_id,
                "job_id": job_id,
                "is_running": True,
                "status": "running",
                "stage": "running",
                "action": action,
                "op": action,
                "target": target,
                "percent": 1,
                "processed": 0,
                "total": 0,
                "bytes_done": 0,
                "total_bytes": 0,
                "eta_seconds": None,
                "started_at": now,
                "updated_at": now,
                "finished_at": None,
                "result": None,
                "error": None,
            }

        def _on_progress(processed: int, total: int, bytes_done: int, total_bytes: int) -> None:
            ratio = (bytes_done / total_bytes) if total_bytes > 0 else (processed / max(1, total))
            ratio = max(0.0, min(1.0, ratio))
            pct = min(99, max(1, int(round(ratio * 99))))
            elapsed = max(0.0, time.time() - now)
            eta: Optional[float] = None
            if ratio > 0.01 and elapsed > 0.0:
                eta = round(max(0.0, elapsed * (1.0 - ratio) / ratio), 1)
            self._update_job(
                inst_id,
                percent=pct,
                processed=int(processed),
                total=int(total),
                bytes_done=int(bytes_done),
                total_bytes=int(total_bytes),
                eta_seconds=eta,
            )

        def _runner() -> None:
            with instance_scope(inst_id):
                try:
                    result = worker_fn(_on_progress)
                    self._update_job(
                        inst_id,
                        is_running=False,
                        status="completed",
                        stage="completed",
                        percent=100,
                        eta_seconds=0.0,
                        finished_at=time.time(),
                        result=result,
                        error=None,
                    )
                except HTTPException as he:
                    self._update_job(
                        inst_id,
                        is_running=False,
                        status="failed",
                        stage="error",
                        eta_seconds=None,
                        finished_at=time.time(),
                        error=str(he.detail),
                    )
                except Exception as exc:
                    self._update_job(
                        inst_id,
                        is_running=False,
                        status="failed",
                        stage="error",
                        eta_seconds=None,
                        finished_at=time.time(),
                        error=str(exc),
                    )

        with instance_scope(inst_id):
            run_in_thread_with_context(_runner, daemon=True, name=f"ark-filejob-{inst_id}-{action}")

        return {
            "status": "started",
            "job_id": job_id,
            "instance_id": inst_id,
            "action": action,
            "target": target,
        }

    def start_unzip_job(
        self,
        relative_zip_path: str,
        target_relative_dir: str = "",
        *,
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        # Validación rápida previa para fallar de inmediato ante path traversal o ZIP inexistente
        zip_path = self._resolve_safe_path(relative_zip_path)
        self._resolve_safe_path(target_relative_dir)
        if not zip_path.exists() or not zip_path.is_file():
            raise HTTPException(status_code=404, detail="Archivo ZIP no encontrado")
        return self.start_background_job(
            "unzip",
            Path(relative_zip_path).name or relative_zip_path,
            lambda cb: self.extract_zip(relative_zip_path, target_relative_dir, progress_callback=cb),
            instance_id=instance_id,
        )

    def start_compress_job(
        self,
        relative_path: str,
        *,
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        target = self._resolve_safe_path(relative_path)
        if not target.exists():
            raise HTTPException(status_code=404, detail="Elemento no encontrado")
        return self.start_background_job(
            "compress",
            target.name,
            lambda cb: self.compress_item(relative_path, progress_callback=cb),
            instance_id=instance_id,
        )

    def start_bulk_compress_job(
        self,
        paths: List[str],
        target_dir: str = "",
        archive_name: str = "",
        *,
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not paths:
            raise HTTPException(status_code=400, detail="Debes indicar al menos una ruta para comprimir")
        self._resolve_safe_path(target_dir)
        label = (archive_name or "archive.zip").strip() or "archive.zip"
        return self.start_background_job(
            "bulk-compress",
            label,
            lambda cb: self.bulk_compress(paths, target_dir, archive_name, progress_callback=cb),
            instance_id=instance_id,
        )

    def reset_jobs(self) -> None:
        """Limpia el estado de trabajos y sesiones de subida en memoria (útil para tests)."""
        with self._jobs_lock:
            self._jobs.clear()
        with self._uploads_lock:
            self._upload_sessions.clear()


file_manager = FileManager()
