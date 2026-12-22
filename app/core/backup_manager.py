import os
import time
import tarfile
import shutil
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

from app.config import settings
from app.core.instance_context import DEFAULT_INSTANCE_ID
from app.core.instance_registry import InstanceRuntime, instance_registry
from app.core.process_manager import process_manager
from app.core.webhook_manager import webhook_manager

logger = logging.getLogger("arkserver.backups")

BACKUP_INTERVAL_MIN_HOURS = 1
BACKUP_INTERVAL_MAX_HOURS = 168
BACKUP_MAX_COUNT_MIN = 1
BACKUP_MAX_COUNT_MAX = 500

SHARED_BACKUP_POLICY_FIELDS = (
    "auto_backup_enabled",
    "auto_backup_interval_hours",
    "backup_max_count",
    "pre_command",
    "pre_command_delay_seconds",
    "post_command",
)


def _is_rcon_error_response(resp: Any) -> bool:
    if not isinstance(resp, str):
        return False
    low = resp.strip().lower()
    return (
        low.startswith("error:")
        or low.startswith("error de conexión rcon")
        or low.startswith("error ejecutando comando")
    )


class BackupManager:
    """
    Gestiona la creación, restauración, rotación y descarga de copias de seguridad de ARK
    conservando la jerarquía nativa organizada idéntica a ark-server-docker:
    Saved/
      ├── SavedArks/ (Map.ark, *.arkprofile, *.arktribe)
      ├── Config/LinuxServer/ (Game.ini, GameUserSettings.ini)
      └── SaveGames/
    """
    def __init__(self):
        self.backup_dir: Path = settings.backups_dir
        self.saved_dir: Path = settings.ark_data_dir / "ShooterGame" / "Saved"

    def _get_db_if_ready(self) -> Optional[Any]:
        try:
            from app.core.database import db
        except Exception:
            return None
        if db._initialized or db.db_path.exists():
            return db
        return None

    def _resolve_instance_id(self, instance_id: Optional[str] = None) -> str:
        return instance_registry.resolve_instance_id(instance_id, default=DEFAULT_INSTANCE_ID)

    def _resolve_runtime(self, instance_id: Optional[str] = None) -> Optional[InstanceRuntime]:
        """Resuelve el runtime de la instancia sin caer en 'main' para nodos secundarios."""
        return instance_registry.resolve_runtime(instance_id, default=DEFAULT_INSTANCE_ID)

    @staticmethod
    def _validate_policy_hooks(
        pre_command: Any,
        pre_command_delay_seconds: Any,
        post_command: Any,
    ) -> Dict[str, Any]:
        from app.core.task_scheduler import (
            validate_pre_command_delay,
            validate_rcon_hook_command,
        )
        return {
            "pre_command": validate_rcon_hook_command(pre_command, field_name="pre_command"),
            "pre_command_delay_seconds": validate_pre_command_delay(
                pre_command_delay_seconds, field_name="pre_command_delay_seconds"
            ),
            "post_command": validate_rcon_hook_command(post_command, field_name="post_command"),
        }

    def get_policy(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Obtiene la política de respaldos programados (incluyendo pre/post y espera) desde SQLite."""
        iid = self._resolve_instance_id(instance_id)
        cfg = settings.runtime_config if isinstance(settings.runtime_config, dict) else {}

        stored: Dict[str, Any] = {}
        tasks_stored: Dict[str, Any] = {}
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                raw = db_obj.get_meta_json(f"backup_policy:{iid}", default=None)
                if isinstance(raw, dict):
                    stored = raw
            except Exception as exc:
                logger.debug(f"[BackupManager] Error leyendo backup_policy:{iid} desde SQLite: {exc}")
            try:
                raw_tasks = db_obj.get_meta_json(f"tasks_config:{iid}", default=None)
                if isinstance(raw_tasks, dict):
                    tasks_stored = raw_tasks
            except Exception as exc:
                logger.debug(f"[BackupManager] Error leyendo tasks_config:{iid} desde SQLite: {exc}")

        base = cfg if iid == DEFAULT_INSTANCE_ID else {}

        def _pick(key: str, default: Any) -> Any:
            if key in stored:
                return stored[key]
            if key in tasks_stored:
                return tasks_stored[key]
            if key in base:
                return base[key]
            return default

        try:
            hooks = self._validate_policy_hooks(
                _pick("pre_command", ""),
                _pick("pre_command_delay_seconds", 0),
                _pick("post_command", ""),
            )
        except ValueError:
            hooks = {
                "pre_command": "",
                "pre_command_delay_seconds": 0,
                "post_command": "",
            }

        try:
            interval_hours = int(_pick("auto_backup_interval_hours", os.getenv("BACKUP_INTERVAL_HOURS", 6)))
        except Exception:
            interval_hours = 6
        interval_hours = max(BACKUP_INTERVAL_MIN_HOURS, min(BACKUP_INTERVAL_MAX_HOURS, interval_hours))

        try:
            max_count = int(_pick("backup_max_count", os.getenv("BACKUP_MAX_COUNT", 10)))
        except Exception:
            max_count = 10
        max_count = max(BACKUP_MAX_COUNT_MIN, min(BACKUP_MAX_COUNT_MAX, max_count))

        return {
            "instance_id": iid,
            "auto_backup_enabled": bool(_pick("auto_backup_enabled", True)),
            "auto_backup_interval_hours": interval_hours,
            "backup_max_count": max_count,
            "pre_command": hooks["pre_command"],
            "pre_command_delay_seconds": hooks["pre_command_delay_seconds"],
            "post_command": hooks["post_command"],
        }

    def save_policy(
        self,
        payload: Dict[str, Any],
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Valida y persiste la política de respaldos programados en SQLite por instancia."""
        if not isinstance(payload, dict):
            raise ValueError("El payload de política de respaldos debe ser un objeto JSON.")

        iid = self._resolve_instance_id(instance_id)
        current = self.get_policy(iid)
        updated = dict(current)

        if "pre_command" in payload or "pre_command_delay_seconds" in payload or "post_command" in payload:
            hooks = self._validate_policy_hooks(
                payload["pre_command"] if "pre_command" in payload else updated["pre_command"],
                payload["pre_command_delay_seconds"]
                if "pre_command_delay_seconds" in payload
                else updated["pre_command_delay_seconds"],
                payload["post_command"] if "post_command" in payload else updated["post_command"],
            )
            updated.update(hooks)

        if "auto_backup_enabled" in payload and payload["auto_backup_enabled"] is not None:
            updated["auto_backup_enabled"] = bool(payload["auto_backup_enabled"])
        elif "enabled" in payload and payload["enabled"] is not None:
            updated["auto_backup_enabled"] = bool(payload["enabled"])

        raw_interval = payload.get("auto_backup_interval_hours", payload.get("interval_hours"))
        if raw_interval is not None:
            if isinstance(raw_interval, bool) or isinstance(raw_interval, float):
                raise ValueError("'auto_backup_interval_hours' debe ser un entero entre 1 y 168.")
            parsed_interval = int(raw_interval)
            if parsed_interval < BACKUP_INTERVAL_MIN_HOURS or parsed_interval > BACKUP_INTERVAL_MAX_HOURS:
                raise ValueError(
                    f"'auto_backup_interval_hours' fuera de rango ({BACKUP_INTERVAL_MIN_HOURS}..{BACKUP_INTERVAL_MAX_HOURS})."
                )
            updated["auto_backup_interval_hours"] = parsed_interval

        raw_max = payload.get("backup_max_count", payload.get("max_count"))
        if raw_max is not None:
            if isinstance(raw_max, bool) or isinstance(raw_max, float):
                raise ValueError("'backup_max_count' debe ser un entero entre 1 y 500.")
            parsed_max = int(raw_max)
            if parsed_max < BACKUP_MAX_COUNT_MIN or parsed_max > BACKUP_MAX_COUNT_MAX:
                raise ValueError(
                    f"'backup_max_count' fuera de rango ({BACKUP_MAX_COUNT_MIN}..{BACKUP_MAX_COUNT_MAX})."
                )
            updated["backup_max_count"] = parsed_max

        updated["instance_id"] = iid

        from app.core.database import db
        db.set_meta_json(f"backup_policy:{iid}", updated)

        # Sincronización bidireccional con tasks_config:{iid} para los 6 campos compartidos
        raw_tasks_cfg = db.get_meta_json(f"tasks_config:{iid}", default=None)
        synced_tasks_cfg = dict(raw_tasks_cfg) if isinstance(raw_tasks_cfg, dict) else {}
        synced_tasks_cfg["instance_id"] = iid
        for shared_key in SHARED_BACKUP_POLICY_FIELDS:
            synced_tasks_cfg[shared_key] = updated[shared_key]
        db.set_meta_json(f"tasks_config:{iid}", synced_tasks_cfg)

        if iid == DEFAULT_INSTANCE_ID:
            settings.save_runtime_config(
                {k: updated[k] for k in SHARED_BACKUP_POLICY_FIELDS}
            )

        return updated

    async def _run_rcon_hook(
        self,
        command: str,
        *,
        instance_id: str,
        phase: str = "pre",
    ) -> Dict[str, Any]:
        """Ejecuta un comando RCON pre/post aislado por instancia; tolera fallos/RCON offline."""
        from app.core.task_scheduler import validate_rcon_hook_command

        cleaned_cmd = validate_rcon_hook_command(command, field_name=f"{phase}_command")
        if not cleaned_cmd:
            return {
                "executed": False,
                "skipped": True,
                "ok": True,
                "response": "",
                "instance_id": instance_id,
            }

        rt = self._resolve_runtime(instance_id)
        if rt is None:
            logger.warning(
                f"[BackupManager] Instancia '{instance_id}' no registrada; omitiendo {phase}_command RCON."
            )
            return {
                "executed": False,
                "skipped": False,
                "ok": False,
                "error": "instance_not_registered",
                "response": "",
                "instance_id": instance_id,
            }

        try:
            resp = await rt.rcon.send_command(cleaned_cmd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[BackupManager] Falló {phase}_command RCON en '{instance_id}' ({cleaned_cmd!r}): {exc}"
            )
            return {
                "executed": True,
                "skipped": False,
                "ok": False,
                "error": str(exc),
                "response": "",
                "instance_id": instance_id,
            }

        if _is_rcon_error_response(resp):
            logger.warning(
                f"[BackupManager] RCON offline o error en {phase}_command para '{instance_id}' ({cleaned_cmd!r}): {resp}"
            )
            return {
                "executed": True,
                "skipped": False,
                "ok": False,
                "error": str(resp),
                "response": str(resp),
                "instance_id": instance_id,
            }

        return {
            "executed": True,
            "skipped": False,
            "ok": True,
            "response": str(resp or ""),
            "instance_id": instance_id,
        }

    def list_backups(self) -> List[Dict[str, Any]]:
        """Lista todos los archivos de respaldo (.tar.gz, .tar.bz2, .zip, .tgz) en orden cronológico."""
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        results = []
        valid_exts = (".tar.gz", ".tar.bz2", ".tgz", ".zip")
        try:
            for item in self.backup_dir.iterdir():
                if item.is_file() and any(item.name.endswith(ext) for ext in valid_exts):
                    stat = item.stat()
                    size_mb = round(stat.st_size / (1024 * 1024), 2)
                    created_str = datetime.fromtimestamp(stat.st_mtime).strftime("%d/%m/%Y %H:%M:%S")
                    results.append({
                        "filename": item.name,
                        "size_mb": size_mb,
                        "created_at": created_str,
                        "timestamp": stat.st_mtime
                    })
        except Exception:
            pass
        results.sort(key=lambda x: x["timestamp"], reverse=True)
        return results

    async def create_backup(
        self,
        custom_name: Optional[str] = None,
        *,
        instance_id: Optional[str] = None,
        max_keep: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Crea una copia de seguridad estructurada compatible con ark-server-docker (flujo manual intacto)."""
        iid = self._resolve_instance_id(instance_id)
        rt = self._resolve_runtime(iid)
        self.backup_dir.mkdir(parents=True, exist_ok=True)

        # 0. Verificar cuota de disco DISK_QUOTA_GB antes de crear el respaldo
        if settings.disk_quota_bytes > 0:
            ok_quota, _used_b, _quota_b = settings.check_disk_quota(0)
            if not ok_quota:
                from fastapi import HTTPException
                raise HTTPException(
                    status_code=507,
                    detail=f"Cuota de disco excedida (límite DISK_QUOTA_GB={settings.disk_quota_gb} GB). Libera espacio o aumenta la cuota.",
                )

        # 1. Forzar guardado del mundo si el servidor está corriendo
        if rt is not None and process_manager.get_status(iid) == "RUNNING":
            try:
                await rt.rcon.save_world()
                await asyncio.sleep(2)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(f"[BackupManager] SaveWorld previo al respaldo falló en '{iid}': {exc}")

        now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        prefix = f"ark_backup_{custom_name.strip()}" if custom_name and custom_name.strip() != "auto" else f"ark_backup_{now_str}"
        clean_name = "".join(c for c in prefix if c.isalnum() or c in ("-", "_")) + ".tar.gz"
        out_path = self.backup_dir / clean_name

        def _do_compress():
            # Crear directorio temporal para organizar el respaldo idéntico a ark-server-docker
            staging = self.backup_dir / f".staging_{int(time.time())}"
            staging.mkdir(parents=True, exist_ok=True)

            target_saved = staging / "Saved"
            target_arks = target_saved / "SavedArks"
            target_config = target_saved / "Config" / "LinuxServer"
            target_savegames = target_saved / "SaveGames"
            target_arks.mkdir(parents=True, exist_ok=True)
            target_config.mkdir(parents=True, exist_ok=True)

            source_config = self.saved_dir / "Config" / "LinuxServer"
            source_savegames = self.saved_dir / "SaveGames"

            # Copiar archivos de mapa, perfiles y tribus desde cualquier directorio de guardado válido
            possible_ark_dirs = [
                self.saved_dir / "SavedArks",
                self.saved_dir / f"{settings.world}SavedArks",
                self.saved_dir / f"{settings.world.replace('_P', '')}SavedArks",
                self.saved_dir / settings.world / "SavedArks",
                self.saved_dir / settings.world,
            ]
            if self.saved_dir.exists():
                for sub in self.saved_dir.iterdir():
                    if sub.is_dir() and (sub.name.endswith("SavedArks") or sub.name == settings.world):
                        if sub not in possible_ark_dirs:
                            possible_ark_dirs.append(sub)

            copied_save_files = set()
            for s_dir in possible_ark_dirs:
                if s_dir.exists() and s_dir.is_dir():
                    for f in s_dir.iterdir():
                        if f.is_file():
                            if f.name.endswith((".ark", ".arkprofile", ".arktribe", ".profilebak", ".tribebak")):
                                if f.name not in copied_save_files:
                                    shutil.copy2(f, target_arks / f.name)
                                    copied_save_files.add(f.name)

            # Copiar Game.ini y GameUserSettings.ini
            if source_config.exists():
                for ini in ("Game.ini", "GameUserSettings.ini"):
                    src_ini = source_config / ini
                    if src_ini.exists():
                        shutil.copy2(src_ini, target_config / ini)

            # Copiar SaveGames si existe
            if source_savegames.exists():
                target_savegames.mkdir(parents=True, exist_ok=True)
                for item in source_savegames.iterdir():
                    if item.is_file():
                        shutil.copy2(item, target_savegames / item.name)

            # Agregar README de restauración idéntico a ark-server-docker
            readme_text = (
                "================================================================================\n"
                "          COPIA DE SEGURIDAD ORGANIZADA DE ARK: SURVIVAL EVOLVED\n"
                "================================================================================\n"
                "Estructura:\n"
                "Saved/\n"
                "  ├── SavedArks/ (Mapas, dinosaurios y personajes)\n"
                "  ├── Config/LinuxServer/ (Game.ini y GameUserSettings.ini)\n"
                "  └── SaveGames/\n"
            )
            with open(staging / "LEEME_RESTAURACION.txt", "w", encoding="utf-8") as rf:
                rf.write(readme_text)

            # Empaquetar en tar.gz
            with tarfile.open(out_path, "w:gz") as tar:
                tar.add(target_saved, arcname="Saved")
                tar.add(staging / "LEEME_RESTAURACION.txt", arcname="LEEME_RESTAURACION.txt")

            shutil.rmtree(staging, ignore_errors=True)
            return out_path.stat().st_size

        try:
            file_size = await asyncio.to_thread(_do_compress)
            size_mb = round(file_size / (1024 * 1024), 2)
            keep_limit = int(
                max_keep
                if max_keep is not None
                else settings.runtime_config.get("backup_max_count", os.getenv("BACKUP_MAX_COUNT", "10"))
            )
            self._rotate_backups(keep_limit)
            await process_manager.broadcast_log(
                f"[ARK Server Manager] Copia de seguridad '{clean_name}' completada ({size_mb} MB).",
                instance_id=iid,
            )
            await webhook_manager.notify_backup(clean_name, size_mb)
            return {"success": True, "filename": clean_name, "size_mb": size_mb, "instance_id": iid}
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await process_manager.broadcast_log(
                f"[ARK Server Manager] Error en copia de seguridad: {e}",
                instance_id=iid,
            )
            await webhook_manager.notify_backup_fail(str(e))
            return {"success": False, "error": str(e), "instance_id": iid}

    async def create_scheduled_backup(
        self,
        *,
        instance_id: Optional[str] = None,
        custom_name: Optional[str] = "auto",
        pre_command: Optional[str] = None,
        pre_command_delay_seconds: Optional[int] = None,
        post_command: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Ejecuta respaldo programado con pre_command -> espera configurable -> respaldo -> post_command."""
        iid = self._resolve_instance_id(instance_id)
        policy = self.get_policy(iid)

        hooks = self._validate_policy_hooks(
            policy["pre_command"] if pre_command is None else pre_command,
            policy["pre_command_delay_seconds"]
            if pre_command_delay_seconds is None
            else pre_command_delay_seconds,
            policy["post_command"] if post_command is None else post_command,
        )
        pre_cmd = hooks["pre_command"]
        delay = hooks["pre_command_delay_seconds"]
        post_cmd = hooks["post_command"]

        pre_result: Dict[str, Any] = {
            "executed": False,
            "skipped": True,
            "ok": True,
            "response": "",
            "instance_id": iid,
        }
        if pre_cmd:
            pre_result = await self._run_rcon_hook(pre_cmd, instance_id=iid, phase="pre")

        # Si pre_command está vacío y delay == 0, ejecutar directo sin espera.
        if delay > 0:
            await asyncio.sleep(delay)

        backup_res = await self.create_backup(
            custom_name or "auto",
            instance_id=iid,
            max_keep=policy.get("backup_max_count"),
        )

        post_result: Dict[str, Any] = {
            "executed": False,
            "skipped": True,
            "ok": True,
            "response": "",
            "instance_id": iid,
        }
        if post_cmd:
            post_result = await self._run_rcon_hook(post_cmd, instance_id=iid, phase="post")

        result = dict(backup_res)
        result.update(
            {
                "instance_id": iid,
                "scheduled": True,
                "pre_command_result": pre_result,
                "delay_seconds": delay,
                "post_command_result": post_result,
            }
        )
        return result

    def _resolve_safe_backup_path(self, filename: str) -> Optional[Path]:
        """Valida que filename sea un nombre simple y seguro dentro de self.backup_dir, sin symlinks ni traversal."""
        if not isinstance(filename, str):
            return None
        cleaned = filename.strip()
        if (
            not cleaned
            or cleaned != filename
            or "\x00" in cleaned
            or "/" in cleaned
            or "\\" in cleaned
            or ".." in cleaned
            or cleaned in (".", "..")
        ):
            return None

        p_name = Path(cleaned)
        if p_name.is_absolute() or p_name.name != cleaned or len(p_name.parts) != 1:
            return None

        try:
            if self.backup_dir.is_symlink():
                return None
            base_resolved = self.backup_dir.resolve()
            candidate = self.backup_dir / cleaned

            # Rechazar symlinks en el archivo y en cualquier padre intermedio hasta backup_dir
            cur = candidate
            while True:
                if cur.is_symlink():
                    return None
                if cur == self.backup_dir or cur == cur.parent:
                    break
                cur = cur.parent

            resolved = candidate.resolve()
            resolved.relative_to(base_resolved)
            if resolved == base_resolved:
                return None
            return resolved
        except (ValueError, OSError):
            return None

    @staticmethod
    def _safe_extract_tar(tar: tarfile.TarFile, dest_dir: Path) -> None:
        """Valida todos los miembros de un tar antes de extraer para prevenir TarSlip y symlinks/dispositivos."""
        dest_root = dest_dir.resolve()
        members = tar.getmembers()
        validated_members = []

        for member in members:
            raw_name = member.name
            if not raw_name or "\x00" in raw_name:
                raise ValueError(f"Entrada tar inválida o con byte nulo: {raw_name!r}")

            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise ValueError(
                    f"Entrada tar no permitida (symlink/hardlink/dispositivo): {raw_name!r}"
                )

            if not (member.isreg() or member.isdir()):
                raise ValueError(f"Tipo de entrada tar no soportado: {raw_name!r}")

            normalized = raw_name.replace("\\", "/")
            if normalized.startswith("/") or (len(normalized) >= 2 and normalized[1] == ":"):
                raise ValueError(f"Ruta absoluta rechazada en tar (TarSlip): {raw_name!r}")

            parts = [part for part in normalized.split("/") if part and part != "."]
            if any(part == ".." for part in parts):
                raise ValueError(f"Segmento '..' rechazado en tar (TarSlip): {raw_name!r}")

            target_path = (dest_root.joinpath(*parts) if parts else dest_root).resolve()
            try:
                target_path.relative_to(dest_root)
            except ValueError as exc:
                raise ValueError(
                    f"Ruta fuera del directorio destino rechazada (TarSlip): {raw_name!r}"
                ) from exc

            # Verificar que ningún directorio padre existente dentro de dest_root sea symlink
            check_dir = dest_root
            for part in parts[:-1]:
                check_dir = check_dir / part
                if check_dir.is_symlink():
                    raise ValueError(
                        f"Symlink intermedio detectado en destino: {check_dir}"
                    )

            validated_members.append(member)

        if hasattr(tarfile, "data_filter"):
            tar.extractall(path=dest_root, members=validated_members, filter="data")
        else:
            tar.extractall(path=dest_root, members=validated_members)

    async def restore_backup(self, filename: str) -> Dict[str, Any]:
        """Restaura una copia de seguridad soportando tanto formato organizado como legado."""
        target_file = self._resolve_safe_backup_path(filename)
        if target_file is None:
            return {"success": False, "error": "Nombre de archivo de respaldo inválido."}
        if not target_file.exists() or not target_file.is_file():
            return {"success": False, "error": "El archivo de respaldo no existe."}

        was_running = process_manager.get_status() == "RUNNING"
        if was_running:
            await process_manager.broadcast_log("[ARK Server Manager] Deteniendo servidor para restaurar copia de seguridad...")
            await process_manager.stop_server()
            await asyncio.sleep(2)

        loop = asyncio.get_running_loop()

        def _do_extract():
            shooter_dir = settings.ark_data_dir / "ShooterGame"
            shooter_dir.mkdir(parents=True, exist_ok=True)

            # Modo de lectura automática para tar.gz, tar.bz2, etc.
            with tarfile.open(target_file, "r:*") as tar:
                names = tar.getnames()
                has_saved = any(n.startswith("Saved/") or n.startswith("./Saved/") for n in names)
                if has_saved:
                    self._safe_extract_tar(tar, shooter_dir)
                else:
                    # Formato plano legado: extraer a Saved/SavedArks
                    target_arks = shooter_dir / "Saved" / "SavedArks"
                    target_config = shooter_dir / "Saved" / "Config" / "LinuxServer"
                    target_arks.mkdir(parents=True, exist_ok=True)
                    target_config.mkdir(parents=True, exist_ok=True)

                    temp_dir = self.backup_dir / f".temp_restore_{int(time.time())}"
                    temp_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        self._safe_extract_tar(tar, temp_dir)

                        for root, _, files in os.walk(temp_dir):
                            for f in files:
                                src_p = Path(root) / f
                                if f.endswith(".ark") or f.endswith(".arkprofile") or f.endswith(".arktribe"):
                                    shutil.copy2(src_p, target_arks / f)
                                elif f in ("Game.ini", "GameUserSettings.ini"):
                                    shutil.copy2(src_p, target_config / f)
                    finally:
                        shutil.rmtree(temp_dir, ignore_errors=True)

            # Sincronizar copias si el mapa activo utiliza nombre de carpeta personalizado (ej: ScorchedEarth_PSavedArks)
            clean_world = settings.world.replace("_P", "")
            if clean_world.lower() != "theisland":
                custom_saved_dir = shooter_dir / "Saved" / f"{clean_world}SavedArks"
                source_arks = shooter_dir / "Saved" / "SavedArks"
                if source_arks.exists() and source_arks.is_dir():
                    custom_saved_dir.mkdir(parents=True, exist_ok=True)
                    for f in source_arks.iterdir():
                        if f.is_file() and not (custom_saved_dir / f.name).exists():
                            try:
                                shutil.copy2(f, custom_saved_dir / f.name)
                            except Exception:
                                pass

        try:
            await loop.run_in_executor(None, _do_extract)
            await process_manager.broadcast_log(f"[ARK Server Manager] Copia '{filename}' restaurada exitosamente.")
            await webhook_manager.notify_restore(filename)
            if was_running:
                await process_manager.start_server()
            return {"success": True}
        except Exception as e:
            await process_manager.broadcast_log(f"[ARK Server Manager] Error al restaurar copia: {e}")
            return {"success": False, "error": str(e)}

    def delete_backup(self, filename: str) -> bool:
        target = self._resolve_safe_backup_path(filename)
        if target is None:
            return False
        if target.exists() and target.is_file():
            try:
                target.unlink()
                return True
            except Exception:
                return False
        return False

    def get_backup_path(self, filename: str) -> Optional[Path]:
        target = self._resolve_safe_backup_path(filename)
        if target is None:
            return None
        if target.exists() and target.is_file():
            return target
        return None

    def _rotate_backups(self, max_count: int = 10):
        backups = self.list_backups()
        if len(backups) > max_count:
            to_remove = backups[max_count:]
            for b in to_remove:
                self.delete_backup(b["filename"])

backup_manager = BackupManager()
