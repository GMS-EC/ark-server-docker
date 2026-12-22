from typing import Any, Dict

from fastapi import APIRouter, Depends, HTTPException

from app.core.activity_manager import activity_manager
from app.core.instance_context import get_current_instance_id
from app.core.security import require_auth
from app.core.task_scheduler import (
    task_scheduler,
    validate_pre_command_delay,
    validate_rcon_hook_command,
)

router = APIRouter(tags=["tasks"])

_ALLOWED_ACTIONS = {
    "command",
    "rcon",
    "save_world",
    "saveworld",
    "dino_wipe",
    "dinowipe",
    "destroy_wild_dinos",
    "restart",
    "restart_safe",
    "backup",
}


def _validate_task_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("El payload de tarea debe ser un objeto JSON.")

    pre_cmd = validate_rcon_hook_command(payload.get("pre_command", ""), field_name="pre_command")
    delay = validate_pre_command_delay(
        payload.get("pre_command_delay_seconds", 0),
        field_name="pre_command_delay_seconds",
    )
    post_cmd = validate_rcon_hook_command(payload.get("post_command", ""), field_name="post_command")
    cmd = validate_rcon_hook_command(payload.get("command", ""), field_name="command")

    action = str(payload.get("action") or "command").strip().lower()
    if action not in _ALLOWED_ACTIONS:
        raise ValueError(f"Acción de tarea no soportada: '{action}'.")

    raw_interval = payload.get("interval_minutes", 0)
    if isinstance(raw_interval, bool) or isinstance(raw_interval, float):
        raise ValueError("'interval_minutes' debe ser un entero mayor o igual a 0.")
    try:
        interval_minutes = int(raw_interval or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("'interval_minutes' debe ser un entero mayor o igual a 0.") from exc
    if interval_minutes < 0:
        raise ValueError("'interval_minutes' no puede ser negativo.")

    cfg = payload.get("config")
    if cfg is not None and not isinstance(cfg, dict):
        raise ValueError("'config' debe ser un objeto JSON.")

    clean_task: Dict[str, Any] = {
        "name": str(payload.get("name") or "").strip(),
        "action": action,
        "command": cmd,
        "pre_command": pre_cmd,
        "pre_command_delay_seconds": delay,
        "post_command": post_cmd,
        "schedule_type": str(payload.get("schedule_type") or "interval").strip() or "interval",
        "cron_expression": str(payload.get("cron_expression") or "").strip(),
        "interval_minutes": interval_minutes,
        "enabled": bool(payload.get("enabled", True)),
        "config": cfg or {},
    }
    if payload.get("id"):
        clean_task["id"] = str(payload["id"]).strip()
    if not clean_task["name"]:
        clean_task["name"] = clean_task.get("id") or action
    return clean_task


@router.get("/api/tasks/config", dependencies=[Depends(require_auth)])
async def api_get_tasks_config():
    """Obtiene la configuración de tareas, horarios, watchdog RAM y pre/post comandos de la instancia activa."""
    instance_id = get_current_instance_id()
    return task_scheduler.get_task_config(instance_id=instance_id)


@router.post("/api/tasks/config", dependencies=[Depends(require_auth)])
async def api_save_tasks_config(payload: Dict[str, Any]):
    """Valida y guarda en SQLite la configuración de tareas y pre/post comandos de la instancia activa."""
    instance_id = get_current_instance_id()
    try:
        saved = task_scheduler.save_task_config(payload, instance_id=instance_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    activity_manager.log(
        "Tareas",
        f"Configuración de horarios y tareas automáticas actualizada en '{instance_id}'",
    )
    return {
        "success": True,
        "instance_id": instance_id,
        "config": saved,
    }


@router.get("/api/tasks", dependencies=[Depends(require_auth)])
async def api_list_tasks():
    """Lista las tareas programadas persistidas en SQLite para la instancia activa."""
    instance_id = get_current_instance_id()
    return {
        "instance_id": instance_id,
        "tasks": task_scheduler.get_tasks(instance_id=instance_id),
    }


@router.post("/api/tasks", dependencies=[Depends(require_auth)])
async def api_save_task(payload: Dict[str, Any]):
    """Crea o actualiza una tarea programada con validación estricta de pre/post comandos y delay."""
    instance_id = get_current_instance_id()
    try:
        clean_task = _validate_task_payload(payload)
        saved = task_scheduler.save_task(clean_task, instance_id=instance_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    activity_manager.log(
        "Tareas",
        f"Tarea '{saved.get('name', saved.get('id', ''))}' guardada en '{instance_id}'",
    )
    return {
        "success": True,
        "instance_id": instance_id,
        "task": saved,
    }


@router.delete("/api/tasks/{task_id}", dependencies=[Depends(require_auth)])
async def api_delete_task(task_id: str):
    """Elimina una tarea programada de la instancia activa."""
    instance_id = get_current_instance_id()
    deleted = task_scheduler.delete_task(task_id, instance_id=instance_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Tarea no encontrada en la instancia activa.")

    activity_manager.log("Tareas", f"Tarea '{task_id}' eliminada en '{instance_id}'")
    return {
        "success": True,
        "instance_id": instance_id,
        "task_id": task_id,
    }
