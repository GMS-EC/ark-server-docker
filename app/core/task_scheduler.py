import os
import re
import time
import inspect
import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List, Callable
from pathlib import Path

from app.config import settings
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    instance_scope,
)
from app.core.instance_registry import InstanceRuntime, instance_registry
from app.core.process_manager import process_manager
from app.core.backup_manager import backup_manager
from app.core.webhook_manager import webhook_manager

logger = logging.getLogger("arkserver.tasks")

PRE_COMMAND_DELAY_MIN = 0
PRE_COMMAND_DELAY_MAX = 3600
RCON_HOOK_MAX_LENGTH = 512
_INT_STR_RE = re.compile(r"^-?\d+$")


def validate_pre_command_delay(
    value: Any,
    *,
    field_name: str = "pre_command_delay_seconds",
    default: int = 0,
) -> int:
    """Valida estrictamente un entero en rango 0..3600 (rechaza bool, float y texto no numérico)."""
    if value is None:
        return int(default)
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(
            f"'{field_name}' debe ser un entero entre {PRE_COMMAND_DELAY_MIN} y {PRE_COMMAND_DELAY_MAX}."
        )
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str):
        cleaned = value.strip()
        if not cleaned or not _INT_STR_RE.fullmatch(cleaned):
            raise ValueError(
                f"'{field_name}' debe ser un entero entre {PRE_COMMAND_DELAY_MIN} y {PRE_COMMAND_DELAY_MAX}."
            )
        parsed = int(cleaned)
    else:
        raise ValueError(
            f"'{field_name}' debe ser un entero entre {PRE_COMMAND_DELAY_MIN} y {PRE_COMMAND_DELAY_MAX}."
        )

    if parsed < PRE_COMMAND_DELAY_MIN or parsed > PRE_COMMAND_DELAY_MAX:
        raise ValueError(
            f"'{field_name}' fuera de rango ({PRE_COMMAND_DELAY_MIN}..{PRE_COMMAND_DELAY_MAX}): {parsed}."
        )
    return parsed


def validate_rcon_hook_command(
    value: Any,
    *,
    field_name: str = "command",
    max_length: int = RCON_HOOK_MAX_LENGTH,
) -> str:
    """Valida y recorta un comando RCON de una sola línea sin caracteres de control."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"'{field_name}' debe ser una cadena de texto.")
    if any(ch in ("\r", "\n") or ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValueError(
            f"'{field_name}' no puede contener saltos de línea ni caracteres de control."
        )
    cleaned = value.strip()
    if len(cleaned) > max_length:
        raise ValueError(
            f"'{field_name}' excede la longitud máxima permitida ({max_length} caracteres)."
        )
    return cleaned


def _is_rcon_error_response(resp: Any) -> bool:
    if not isinstance(resp, str):
        return False
    low = resp.strip().lower()
    return (
        low.startswith("error:")
        or low.startswith("error de conexión rcon")
        or low.startswith("error ejecutando comando")
    )

class TaskScheduler:
    """
    Planificador de tareas y automatizaciones para ARK con paridad total con ark-server-docker:
    - Control de Horario de Encendido/Apagado (Power Schedule) respetando jugadores activos y avisos in-game.
    - Reinicio automático periódico cada X horas (AUTO_RESTART_HOURS) con cuenta regresiva.
    - Copias de seguridad automáticas con rotación (BACKUP_INTERVAL_HOURS).
    - Repoblación periódica de dinosaurios salvajes (Dino Wipe).
    - Limpieza automática de logs antiguos y crash dumps (>7 días).
    """
    def __init__(self, instance_id: str = "main"):
        self.instance_id: str = str(instance_id or "main")
        self._running = False
        self._loop_task: Optional[asyncio.Task] = None
        self._last_backup_time = time.time()
        self._last_dino_wipe_time = time.time()
        self._last_restart_time = time.time()
        self._last_cleanup_time = time.time()
        self._schedule_warn_sent = False
        self._tasks: List[Dict[str, Any]] = []
        self._loaded_db_path: Optional[Path] = None
        self.load_tasks()

    def _get_db_if_ready(self) -> Optional[Any]:
        try:
            from app.core.database import db
        except Exception:
            return None
        if db._initialized or db.db_path.exists():
            return db
        return None

    def _ensure_instance_exists(self, db_obj: Any, instance_id: str) -> None:
        """Garantiza la FK tasks.instance_id -> instances(id) antes de escribir."""
        iid = str(instance_id or self.instance_id or "main")
        if db_obj.get_instance(iid) is None:
            db_obj.upsert_instance(
                instance_id=iid,
                name="Principal" if iid == "main" else iid,
                map_name=settings.world,
                alt_save_dir=settings.world,
                server_port=settings.server_port,
                query_port=settings.query_port,
                rcon_port=settings.rcon_port,
                max_players=settings.max_players,
            )

    @staticmethod
    def _normalize_task(task: Dict[str, Any], instance_id: str) -> Dict[str, Any]:
        tid = str(task.get("id") or f"task_{int(time.time() * 1000)}").strip()
        try:
            delay = int(task.get("pre_command_delay_seconds") or 0)
        except Exception:
            delay = 0
        delay = max(0, min(3600, delay))
        try:
            interval_mins = int(task.get("interval_minutes") or 0)
        except Exception:
            interval_mins = 0
        cfg = task.get("config")
        if not isinstance(cfg, dict):
            cfg = {}
        return {
            "id": tid,
            "instance_id": str(instance_id or "main"),
            "name": str(task.get("name") or tid),
            "action": str(task.get("action") or "command"),
            "command": str(task.get("command") or ""),
            "pre_command": str(task.get("pre_command") or ""),
            "pre_command_delay_seconds": delay,
            "post_command": str(task.get("post_command") or ""),
            "schedule_type": str(task.get("schedule_type") or "interval"),
            "cron_expression": str(task.get("cron_expression") or ""),
            "interval_minutes": interval_mins,
            "enabled": bool(task.get("enabled", True)),
            "config": cfg,
            "last_run": task.get("last_run"),
            "created_at": task.get("created_at"),
        }

    def load_tasks(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Carga las tareas programadas desde SQLite (con fallback solo lectura si SQLite aún no está listo)."""
        iid = str(instance_id or self.instance_id or "main")
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                rows = db_obj.load_tasks(iid)
                normalized = [self._normalize_task(r, iid) for r in rows if isinstance(r, dict)]
                if iid == self.instance_id:
                    self._tasks = normalized
                    self._loaded_db_path = db_obj.db_path
                return normalized
            except Exception as e:
                logger.debug(f"Error cargando tareas desde SQLite: {e}")

        # Fallback solo lectura desde runtime_config si SQLite aún no está listo
        raw_tasks = settings.runtime_config.get("tasks") or settings.runtime_config.get("scheduled_tasks")
        if isinstance(raw_tasks, list):
            normalized = [
                self._normalize_task(t, iid)
                for t in raw_tasks
                if isinstance(t, dict)
            ]
            if iid == self.instance_id:
                self._tasks = normalized
            return normalized
        return list(self._tasks) if iid == self.instance_id else []

    def get_tasks(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Devuelve la lista actual de tareas programadas para la instancia."""
        return self.load_tasks(instance_id=instance_id)

    def reload(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Recarga la programación desde SQLite."""
        return self.load_tasks(instance_id=instance_id)

    def save_task(self, task: Dict[str, Any], instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Crea o actualiza una tarea programada en SQLite preservando pre/post comandos y espera."""
        iid = str(instance_id or task.get("instance_id") or self.instance_id or "main")
        normalized = self._normalize_task(task, iid)

        from app.core.database import db
        self._ensure_instance_exists(db, iid)
        saved = db.upsert_task(iid, normalized)
        result = self._normalize_task(saved or normalized, iid)
        if iid == self.instance_id:
            self._loaded_db_path = db.db_path
            self._tasks = self.load_tasks(iid)
        return result

    def save_tasks(self, tasks: List[Dict[str, Any]], instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Reemplaza la lista completa de tareas de una instancia en SQLite."""
        iid = str(instance_id or self.instance_id or "main")
        normalized_list = [
            self._normalize_task(t, iid)
            for t in (tasks or [])
            if isinstance(t, dict)
        ]

        from app.core.database import db
        self._ensure_instance_exists(db, iid)
        db.replace_tasks(iid, normalized_list)
        if iid == self.instance_id:
            self._loaded_db_path = db.db_path
        return self.load_tasks(iid)

    def delete_task(self, task_id: str, instance_id: Optional[str] = None) -> bool:
        """Elimina una tarea programada en SQLite."""
        iid = str(instance_id or self.instance_id or "main")
        from app.core.database import db
        deleted = db.delete_task(iid, str(task_id))
        if iid == self.instance_id:
            self._loaded_db_path = db.db_path
            self._tasks = self.load_tasks(iid)
        return deleted

    def _resolve_instance_id(self, instance_id: Optional[str] = None) -> str:
        return instance_registry.resolve_instance_id(
            instance_id,
            default=self.instance_id or DEFAULT_INSTANCE_ID,
        )

    def _resolve_runtime(self, instance_id: Optional[str] = None) -> Optional[InstanceRuntime]:
        """Obtiene el runtime de la instancia sin caer jamás en 'main' para nodos secundarios."""
        return instance_registry.resolve_runtime(
            instance_id,
            default=self.instance_id or DEFAULT_INSTANCE_ID,
        )

    async def send_rcon_hook(
        self,
        command: str,
        *,
        instance_id: Optional[str] = None,
        phase: str = "pre",
    ) -> Dict[str, Any]:
        """Envía un pre_command o post_command vía RCON de forma asíncrona, aislada por instancia y tolerante a fallos."""
        iid = self._resolve_instance_id(instance_id)
        cleaned_cmd = validate_rcon_hook_command(command, field_name=f"{phase}_command")
        if not cleaned_cmd:
            return {
                "executed": False,
                "skipped": True,
                "ok": True,
                "response": "",
                "instance_id": iid,
            }

        rt = self._resolve_runtime(iid)
        if rt is None:
            warn_msg = f"[TaskScheduler] Instancia '{iid}' no registrada; omitiendo {phase}_command RCON."
            logger.warning(warn_msg)
            return {
                "executed": False,
                "skipped": False,
                "ok": False,
                "error": "instance_not_registered",
                "response": "",
                "instance_id": iid,
            }

        try:
            resp = await rt.rcon.send_command(cleaned_cmd)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                f"[TaskScheduler] Falló {phase}_command RCON en '{iid}' ({cleaned_cmd!r}): {exc}"
            )
            return {
                "executed": True,
                "skipped": False,
                "ok": False,
                "error": str(exc),
                "response": "",
                "instance_id": iid,
            }

        if _is_rcon_error_response(resp):
            logger.warning(
                f"[TaskScheduler] RCON offline o error en {phase}_command para '{iid}' ({cleaned_cmd!r}): {resp}"
            )
            return {
                "executed": True,
                "skipped": False,
                "ok": False,
                "error": str(resp),
                "response": str(resp),
                "instance_id": iid,
            }

        return {
            "executed": True,
            "skipped": False,
            "ok": True,
            "response": str(resp or ""),
            "instance_id": iid,
        }

    async def execute_with_hooks(
        self,
        action_fn: Callable[[], Any],
        *,
        pre_command: str = "",
        pre_command_delay_seconds: int = 0,
        post_command: str = "",
        instance_id: Optional[str] = None,
        action_name: str = "task",
    ) -> Dict[str, Any]:
        """Ejecuta: pre_command -> espera configurable (asyncio.sleep) -> acción -> post_command."""
        iid = self._resolve_instance_id(instance_id)
        pre_cmd = validate_rcon_hook_command(pre_command, field_name="pre_command")
        delay = validate_pre_command_delay(pre_command_delay_seconds)
        post_cmd = validate_rcon_hook_command(post_command, field_name="post_command")

        pre_result: Dict[str, Any] = {
            "executed": False,
            "skipped": True,
            "ok": True,
            "response": "",
            "instance_id": iid,
        }
        if pre_cmd:
            pre_result = await self.send_rcon_hook(pre_cmd, instance_id=iid, phase="pre")

        # Si pre_command está vacío y delay == 0, ejecutar directo sin espera.
        if delay > 0:
            await asyncio.sleep(delay)

        action_ok = True
        action_result: Any = None
        action_error: Optional[str] = None
        try:
            with instance_scope(iid):
                res = action_fn()
                if inspect.isawaitable(res):
                    action_result = await res
                else:
                    action_result = res
            if isinstance(action_result, dict) and action_result.get("success") is False:
                action_ok = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            action_ok = False
            action_error = str(exc)
            logger.error(f"[TaskScheduler] Error ejecutando acción '{action_name}' en '{iid}': {exc}")

        post_result: Dict[str, Any] = {
            "executed": False,
            "skipped": True,
            "ok": True,
            "response": "",
            "instance_id": iid,
        }
        if post_cmd:
            post_result = await self.send_rcon_hook(post_cmd, instance_id=iid, phase="post")

        payload: Dict[str, Any] = {
            "success": action_ok,
            "instance_id": iid,
            "action": action_name,
            "pre_command_result": pre_result,
            "delay_seconds": delay,
            "action_result": action_result,
            "post_command_result": post_result,
        }
        if action_error:
            payload["error"] = action_error
        return payload

    async def execute_task(
        self,
        task: Dict[str, Any],
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Ejecuta una tarea programada con pre_command, espera asíncrona y post_command en su instancia."""
        iid = self._resolve_instance_id(instance_id or task.get("instance_id"))
        action = str(task.get("action") or "command").strip().lower()
        pre_cmd = validate_rcon_hook_command(task.get("pre_command") or "", field_name="pre_command")
        delay = validate_pre_command_delay(task.get("pre_command_delay_seconds", 0))
        post_cmd = validate_rcon_hook_command(task.get("post_command") or "", field_name="post_command")
        command_str = validate_rcon_hook_command(task.get("command") or "", field_name="command")
        cfg = task.get("config") if isinstance(task.get("config"), dict) else {}

        async def _run_action() -> Any:
            rt = self._resolve_runtime(iid)
            if action in ("save_world", "saveworld"):
                if rt is None:
                    raise RuntimeError(f"Instancia '{iid}' no registrada.")
                return await rt.rcon.save_world()
            if action in ("dino_wipe", "dinowipe", "destroy_wild_dinos"):
                if rt is None:
                    raise RuntimeError(f"Instancia '{iid}' no registrada.")
                return await rt.rcon.wipe_wild_dinos()
            if action in ("restart", "restart_safe"):
                countdown = int(cfg.get("countdown_minutes", 0) or 0)
                if countdown > 0:
                    await self.trigger_safe_restart(countdown_minutes=countdown, instance_id=iid)
                    return {"restarted": True, "countdown_minutes": countdown}
                ok = await process_manager.restart_server(instance_id=iid)
                return {"restarted": bool(ok)}
            if action == "backup":
                return await backup_manager.create_backup("auto", instance_id=iid)
            if command_str:
                if rt is None:
                    raise RuntimeError(f"Instancia '{iid}' no registrada.")
                return await rt.rcon.send_command(command_str)
            return None

        result = await self.execute_with_hooks(
            _run_action,
            pre_command=pre_cmd,
            pre_command_delay_seconds=delay,
            post_command=post_cmd,
            instance_id=iid,
            action_name=action,
        )

        task_id = str(task.get("id") or "").strip()
        if task_id:
            db_obj = self._get_db_if_ready()
            if db_obj is not None:
                try:
                    updated_task = dict(task)
                    updated_task["last_run"] = datetime.now(timezone.utc).isoformat()
                    self._ensure_instance_exists(db_obj, iid)
                    db_obj.upsert_task(iid, self._normalize_task(updated_task, iid))
                except Exception as exc:
                    logger.debug(f"[TaskScheduler] No se pudo actualizar last_run para '{task_id}': {exc}")

        return result

    def get_task_config(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Devuelve la configuración de tareas/horarios y hooks pre/post de la instancia desde SQLite."""
        from app.core.backup_manager import SHARED_BACKUP_POLICY_FIELDS

        iid = self._resolve_instance_id(instance_id)
        cfg = settings.runtime_config if isinstance(settings.runtime_config, dict) else {}

        stored: Dict[str, Any] = {}
        policy_stored: Dict[str, Any] = {}
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                raw = db_obj.get_meta_json(f"tasks_config:{iid}", default=None)
                if isinstance(raw, dict):
                    stored = raw
            except Exception as exc:
                logger.debug(f"[TaskScheduler] Error leyendo tasks_config:{iid} desde SQLite: {exc}")
            try:
                raw_policy = db_obj.get_meta_json(f"backup_policy:{iid}", default=None)
                if isinstance(raw_policy, dict):
                    policy_stored = raw_policy
            except Exception as exc:
                logger.debug(f"[TaskScheduler] Error leyendo backup_policy:{iid} desde SQLite: {exc}")

        base = cfg if iid == DEFAULT_INSTANCE_ID else {}

        def _pick(key: str, default: Any) -> Any:
            if key in stored:
                return stored[key]
            if key in SHARED_BACKUP_POLICY_FIELDS and key in policy_stored:
                return policy_stored[key]
            if key in base:
                return base[key]
            return default

        try:
            delay = validate_pre_command_delay(_pick("pre_command_delay_seconds", 0))
        except ValueError:
            delay = 0
        try:
            pre_cmd = validate_rcon_hook_command(_pick("pre_command", ""), field_name="pre_command")
        except ValueError:
            pre_cmd = ""
        try:
            post_cmd = validate_rcon_hook_command(_pick("post_command", ""), field_name="post_command")
        except ValueError:
            post_cmd = ""

        result: Dict[str, Any] = {
            "instance_id": iid,
            "schedule_enabled": bool(_pick("schedule_enabled", False)),
            "schedule_start": str(_pick("schedule_start", "20:00") or "20:00"),
            "schedule_stop": str(_pick("schedule_stop", "00:00") or "00:00"),
            "schedule_warn_mins": int(_pick("schedule_warn_mins", 10) or 10),
            "auto_backup_enabled": bool(_pick("auto_backup_enabled", True)),
            "auto_backup_interval_hours": int(_pick("auto_backup_interval_hours", 6) or 6),
            "backup_max_count": int(_pick("backup_max_count", 10) or 10),
            "auto_dino_wipe_enabled": bool(_pick("auto_dino_wipe_enabled", False)),
            "auto_dino_wipe_hours": int(_pick("auto_dino_wipe_hours", 24) or 24),
            "auto_restart_hours": int(_pick("auto_restart_hours", 0) or 0),
            "watchdog_enabled": bool(_pick("watchdog_enabled", True)),
            "watchdog_ram_threshold_percent": int(_pick("watchdog_ram_threshold_percent", 85) or 85),
            "pre_command": pre_cmd,
            "pre_command_delay_seconds": delay,
            "post_command": post_cmd,
        }
        return result

    def save_task_config(
        self,
        payload: Dict[str, Any],
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Valida y persiste la configuración de tareas (incluyendo pre/post y delay) en SQLite."""
        if not isinstance(payload, dict):
            raise ValueError("El payload de configuración de tareas debe ser un objeto JSON.")

        iid = self._resolve_instance_id(instance_id)
        current = self.get_task_config(iid)
        updated = dict(current)

        if "pre_command" in payload:
            updated["pre_command"] = validate_rcon_hook_command(
                payload["pre_command"], field_name="pre_command"
            )
        if "post_command" in payload:
            updated["post_command"] = validate_rcon_hook_command(
                payload["post_command"], field_name="post_command"
            )
        if "pre_command_delay_seconds" in payload:
            updated["pre_command_delay_seconds"] = validate_pre_command_delay(
                payload["pre_command_delay_seconds"],
                field_name="pre_command_delay_seconds",
            )

        bool_keys = (
            "schedule_enabled",
            "auto_backup_enabled",
            "auto_dino_wipe_enabled",
            "watchdog_enabled",
        )
        for k in bool_keys:
            if k in payload and payload[k] is not None:
                updated[k] = bool(payload[k])

        str_keys = ("schedule_start", "schedule_stop")
        for k in str_keys:
            if k in payload and payload[k] is not None:
                updated[k] = str(payload[k]).strip()

        int_keys = (
            "schedule_warn_mins",
            "auto_backup_interval_hours",
            "backup_max_count",
            "auto_dino_wipe_hours",
            "auto_restart_hours",
            "watchdog_ram_threshold_percent",
        )
        for k in int_keys:
            if k in payload and payload[k] is not None:
                if isinstance(payload[k], bool):
                    raise ValueError(f"'{k}' debe ser un número entero.")
                updated[k] = int(payload[k])

        updated["instance_id"] = iid

        from app.core.backup_manager import SHARED_BACKUP_POLICY_FIELDS
        from app.core.database import db
        db.set_meta_json(f"tasks_config:{iid}", updated)

        # Sincronización bidireccional con backup_policy:{iid} para los 6 campos compartidos
        raw_policy = db.get_meta_json(f"backup_policy:{iid}", default=None)
        synced_policy = dict(raw_policy) if isinstance(raw_policy, dict) else {}
        synced_policy["instance_id"] = iid
        for shared_key in SHARED_BACKUP_POLICY_FIELDS:
            synced_policy[shared_key] = updated[shared_key]
        db.set_meta_json(f"backup_policy:{iid}", synced_policy)

        if iid == DEFAULT_INSTANCE_ID:
            legacy_sync = {k: v for k, v in updated.items() if k != "instance_id"}
            settings.save_runtime_config(legacy_sync)

        return updated

    def start_loop(self):
        if not self._running:
            self._running = True
            self._loop_task = asyncio.create_task(self._scheduler_loop())

    def stop_loop(self):
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()

    async def _scheduler_loop(self):
        while self._running:
            try:
                now = time.time()
                iid = self.instance_id
                cfg = self.get_task_config(iid)

                # 1. Horario de Encendido / Apagado (Power Schedule)
                await self._check_power_schedule()

                # 2. Copia de seguridad automática (con pre_command -> espera -> respaldo -> post_command)
                backup_enabled = cfg.get("auto_backup_enabled", True) and os.getenv("BACKUP_ENABLED", "true").lower() in ("true", "1", "yes")
                if backup_enabled:
                    interval_sec = int(cfg.get("auto_backup_interval_hours", os.getenv("BACKUP_INTERVAL_HOURS", 6))) * 3600
                    if now - self._last_backup_time >= interval_sec:
                        self._last_backup_time = now
                        logger.info(f"Ejecutando copia de seguridad programada para '{iid}'...")
                        await backup_manager.create_scheduled_backup(instance_id=iid)

                # 3. Dino Wipe automático
                if cfg.get("auto_dino_wipe_enabled", False):
                    wipe_interval_sec = int(cfg.get("auto_dino_wipe_hours", 24)) * 3600
                    if now - self._last_dino_wipe_time >= wipe_interval_sec:
                        self._last_dino_wipe_time = now
                        if process_manager.get_status(iid) == "RUNNING":
                            logger.info(f"Ejecutando Dino Wipe programado para '{iid}'...")
                            async def _do_dino_wipe():
                                rt = self._resolve_runtime(iid)
                                await process_manager.broadcast_log(
                                    "[ARK Server Manager] Tarea automática: Ejecutando DestroyWildDinos...",
                                    instance_id=iid,
                                )
                                if rt is not None:
                                    await rt.rcon.wipe_wild_dinos()
                                await webhook_manager.notify_dino_wipe()

                            await self.execute_with_hooks(
                                _do_dino_wipe,
                                pre_command=cfg.get("pre_command", ""),
                                pre_command_delay_seconds=cfg.get("pre_command_delay_seconds", 0),
                                post_command=cfg.get("post_command", ""),
                                instance_id=iid,
                                action_name="dino_wipe",
                            )

                # 4. Reinicio automático periódico (AUTO_RESTART_HOURS)
                restart_hours = int(cfg.get("auto_restart_hours", os.getenv("AUTO_RESTART_HOURS", 0)))
                if restart_hours > 0:
                    restart_interval_sec = restart_hours * 3600
                    if now - self._last_restart_time >= restart_interval_sec:
                        self._last_restart_time = now
                        if process_manager.get_status(iid) == "RUNNING":
                            logger.info(f"Iniciando reinicio automático periódico para '{iid}' (cada {restart_hours}h)...")
                            await webhook_manager.notify_restart(restart_hours)

                            async def _do_scheduled_restart():
                                await self.execute_with_hooks(
                                    lambda: self.trigger_safe_restart(countdown_minutes=5, instance_id=iid),
                                    pre_command=cfg.get("pre_command", ""),
                                    pre_command_delay_seconds=cfg.get("pre_command_delay_seconds", 0),
                                    post_command=cfg.get("post_command", ""),
                                    instance_id=iid,
                                    action_name="restart_safe",
                                )

                            asyncio.create_task(_do_scheduled_restart())

                # 5. Limpieza periódica de logs antiguos y crash dumps (>7 días)
                if now - self._last_cleanup_time >= 86400:
                    self._last_cleanup_time = now
                    self._cleanup_old_logs()

            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error(f"Error en bucle de tareas: {e}")

            await asyncio.sleep(30)

    async def _check_power_schedule(self):
        """Monitorea la ventana de horario de juego configurada."""
        cfg = settings.runtime_config
        schedule_enabled = str(cfg.get("schedule_enabled", os.getenv("SCHEDULE_ENABLED", "false"))).lower() in ("true", "1", "yes")
        if not schedule_enabled:
            return

        start_str = cfg.get("schedule_start", os.getenv("SCHEDULE_START", "20:00"))
        stop_str = cfg.get("schedule_stop", os.getenv("SCHEDULE_STOP", "00:00"))
        warn_mins = int(cfg.get("schedule_warn_mins", cfg.get("schedule_warn_minutes", os.getenv("SCHEDULE_WARN_MINUTES", 10))))

        try:
            now_dt = datetime.now()
            now_minutes = now_dt.hour * 60 + now_dt.minute

            s_h, s_m = map(int, start_str.split(":"))
            start_minutes = s_h * 60 + s_m

            e_h, e_m = map(int, stop_str.split(":"))
            stop_minutes = e_h * 60 + e_m

            if start_minutes <= stop_minutes:
                in_window = start_minutes <= now_minutes < stop_minutes
                mins_until_stop = stop_minutes - now_minutes
            else:
                in_window = (now_minutes >= start_minutes) or (now_minutes < stop_minutes)
                if now_minutes >= start_minutes:
                    mins_until_stop = 1440 - now_minutes + stop_minutes
                else:
                    mins_until_stop = stop_minutes - now_minutes

            server_status = process_manager.get_status()

            # Caso A: Dentro de la ventana y el servidor está apagado -> autoencender
            if in_window:
                self._schedule_warn_sent = False
                if server_status == "OFFLINE" and process_manager.is_installed():
                    await process_manager.broadcast_log(f"[Horario] Dentro de horario activo ({start_str} - {stop_str}). Encendiendo servidor...")
                    await webhook_manager.notify_starting()
                    await process_manager.start_server()

            # Caso B: Servidor corriendo y aproximándose al límite de parada
            elif server_status == "RUNNING":
                if 0 < mins_until_stop <= warn_mins and not self._schedule_warn_sent:
                    warn_msg = f"[HORARIO] El horario activo finaliza en {mins_until_stop} min. El servidor se apagara en {stop_str}."
                    await process_manager.broadcast_log(f"[Horario] {warn_msg}")
                    await process_manager.rcon.broadcast(warn_msg)
                    await webhook_manager.notify_shutdown_warn(mins_until_stop)
                    self._schedule_warn_sent = True

                # Al llegar a la hora de parada, verificar jugadores activos
                if mins_until_stop <= 0 or not in_window:
                    # Consultar si hay jugadores
                    players = await process_manager.rcon.list_players()
                    if len(players) > 0:
                        await process_manager.broadcast_log(f"[Horario] Hora de apagado ({stop_str}) alcanzada pero hay {len(players)} superviviente(s) conectados. Posponiendo...")
                    else:
                        await process_manager.broadcast_log(f"[Horario] Hora de apagado ({stop_str}) alcanzada y 0 jugadores. Deteniendo servidor...")
                        await webhook_manager.send_discord_embed("SHUTDOWN")
                        await process_manager.stop_server()
                        self._schedule_warn_sent = False

        except Exception as e:
            logger.debug(f"Error evaluando horario programado: {e}")

    def _cleanup_old_logs(self):
        """Purga crash dumps (.dmp) y logs antiguos de más de 7 días."""
        cutoff = time.time() - (7 * 86400)
        logs_dirs = [
            settings.ark_data_dir / "ShooterGame" / "Saved" / "Logs",
            Path("/var/log/arktools")
        ]
        for ldir in logs_dirs:
            if ldir.exists() and ldir.is_dir():
                try:
                    for item in ldir.iterdir():
                        if item.is_file() and item.stat().st_mtime < cutoff:
                            if item.suffix in (".dmp", ".log", ".crashdump"):
                                item.unlink()
                except Exception:
                    pass

    async def trigger_safe_restart(
        self,
        countdown_minutes: int = 5,
        instance_id: Optional[str] = None,
    ):
        """Inicia un reinicio seguro con avisos in-game y guardado de mundo."""
        iid = self._resolve_instance_id(instance_id)
        rt = self._resolve_runtime(iid)
        if process_manager.get_status(iid) != "RUNNING":
            await process_manager.restart_server(instance_id=iid)
            return

        minutes_left = countdown_minutes
        while minutes_left > 0:
            msg = f"ATENCION: El servidor se reiniciara en {minutes_left} minuto{'s' if minutes_left > 1 else ''}."
            await process_manager.broadcast_log(f"[ARK Server Manager] {msg}", instance_id=iid)
            if rt is not None:
                await rt.rcon.broadcast(msg)

            if minutes_left > 1:
                await asyncio.sleep(60)
                minutes_left -= 1
            else:
                await asyncio.sleep(50)
                if rt is not None:
                    await rt.rcon.broadcast("El servidor se reinicia en 10 segundos! Guardando...")
                await asyncio.sleep(10)
                minutes_left = 0

        await process_manager.restart_server(instance_id=iid)

task_scheduler = TaskScheduler()
