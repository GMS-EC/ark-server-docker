from typing import Any, Dict, Tuple

from fastapi import APIRouter, Depends, HTTPException

from app.config import settings
from app.core.activity_manager import activity_manager
from app.core.ark_settings_manager import ark_settings_manager
from app.core.database import db
from app.core.instance_context import get_current_instance_id
from app.core.process_manager import (
    CRASH_MAX_RETRIES_MAX,
    CRASH_MAX_RETRIES_MIN,
    CRASH_RESTART_DELAY_SECONDS_MAX,
    CRASH_RESTART_DELAY_SECONDS_MIN,
    CRASH_WINDOW_SECONDS_MAX,
    CRASH_WINDOW_SECONDS_MIN,
    process_manager,
)
from app.core.security import require_auth

router = APIRouter(tags=["settings"])

CRASH_LOOP_RANGES: Dict[str, Tuple[int, int]] = {
    "crash_max_retries": (CRASH_MAX_RETRIES_MIN, CRASH_MAX_RETRIES_MAX),
    "crash_window_seconds": (CRASH_WINDOW_SECONDS_MIN, CRASH_WINDOW_SECONDS_MAX),
    "crash_restart_delay_seconds": (
        CRASH_RESTART_DELAY_SECONDS_MIN,
        CRASH_RESTART_DELAY_SECONDS_MAX,
    ),
}


def _validate_crash_loop_param(name: str, raw_value: Any, min_val: int, max_val: int) -> int:
    if raw_value is None or isinstance(raw_value, bool) or isinstance(raw_value, float):
        raise HTTPException(
            status_code=422,
            detail=f"Parámetro '{name}' inválido: debe ser un entero entre {min_val} y {max_val}.",
        )
    if isinstance(raw_value, str):
        cleaned = raw_value.strip()
        if not cleaned or (cleaned.startswith("-") and not cleaned[1:].isdigit()) or (
            not cleaned.startswith("-") and not cleaned.isdigit()
        ):
            raise HTTPException(
                status_code=422,
                detail=f"Parámetro '{name}' inválido: debe ser un entero entre {min_val} y {max_val}.",
            )
        parsed = int(cleaned)
    elif isinstance(raw_value, int):
        parsed = raw_value
    else:
        raise HTTPException(
            status_code=422,
            detail=f"Parámetro '{name}' inválido: debe ser un entero entre {min_val} y {max_val}.",
        )

    if parsed < min_val or parsed > max_val:
        raise HTTPException(
            status_code=422,
            detail=f"Parámetro '{name}' fuera de rango ({min_val}..{max_val}): recibido {parsed}.",
        )
    return parsed


def _extract_and_validate_crash_loop_updates(payload: Dict[str, Any]) -> Dict[str, int]:
    """Extrae y valida parámetros crash-loop desde crash_loop, server o raíz del payload."""
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="Payload de configuración inválido.")

    sources = []
    if isinstance(payload.get("server"), dict):
        sources.append(payload["server"])
    if isinstance(payload.get("crash_loop"), dict):
        sources.append(payload["crash_loop"])
    sources.append(payload)

    updates: Dict[str, int] = {}
    for key, (min_val, max_val) in CRASH_LOOP_RANGES.items():
        found = False
        raw_val: Any = None
        for src in sources:
            if key in src:
                found = True
                raw_val = src[key]
        if found:
            updates[key] = _validate_crash_loop_param(key, raw_val, min_val, max_val)
    return updates


def _build_settings_response() -> Dict[str, Any]:
    data = ark_settings_manager.get_all_settings()
    crash_cfg = process_manager.get_crash_loop_config()
    data["crash_loop"] = crash_cfg
    if isinstance(data.get("server"), dict):
        data["server"].update(crash_cfg)
    return data


@router.get("/api/settings", dependencies=[Depends(require_auth)])
async def api_get_settings():
    return _build_settings_response()


@router.get("/api/server/settings", dependencies=[Depends(require_auth)])
async def api_get_server_settings_alias():
    return _build_settings_response()


@router.post("/api/settings", dependencies=[Depends(require_auth)])
async def api_save_settings(payload: Dict[str, Any]):
    crash_updates = _extract_and_validate_crash_loop_updates(payload)

    ok = True
    if any(section in payload for section in ("server", "multipliers", "rules")):
        ok = ark_settings_manager.save_settings(payload)

    if crash_updates:
        settings.save_runtime_config(crash_updates)

    activity_manager.log("Configuración", "Configuraciones de ARK actualizadas")
    return {
        "success": ok,
        "crash_loop": process_manager.get_crash_loop_config(),
    }


@router.get("/api/server/alerts", dependencies=[Depends(require_auth)])
async def api_get_server_alerts():
    """Devuelve las alertas persistentes activas de la instancia actual."""
    instance_id = get_current_instance_id()
    alerts = db.list_active_instance_alerts(instance_id)
    return {
        "instance_id": instance_id,
        "alerts": alerts,
        "count": len(alerts),
        "crash_loop_stopped": process_manager.is_crash_loop_stopped(instance_id),
    }


@router.post("/api/server/alerts/{alert_id}/dismiss", dependencies=[Depends(require_auth)])
async def api_dismiss_server_alert(alert_id: int):
    """Descarta una alerta persistente solo si pertenece a la instancia activa."""
    if alert_id <= 0:
        raise HTTPException(status_code=400, detail="alert_id inválido.")

    instance_id = get_current_instance_id()
    dismissed = db.dismiss_instance_alert(instance_id, alert_id)
    if not dismissed:
        raise HTTPException(
            status_code=404,
            detail="Alerta no encontrada o no pertenece a la instancia activa.",
        )

    activity_manager.log(
        "Alertas",
        f"Alerta #{alert_id} descartada en instancia '{instance_id}'",
    )
    return {
        "success": True,
        "alert_id": alert_id,
        "instance_id": instance_id,
    }
