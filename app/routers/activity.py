import json
import time
import unicodedata
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status

from app.core.activity_manager import activity_manager
from app.core.security import require_auth

router = APIRouter(
    prefix="/api/activity",
    tags=["activity"],
    dependencies=[Depends(require_auth)],
)

ALLOWED_CATEGORIES = (
    "all",
    "players",
    "errors",
    "config",
    "backups",
    "tasks",
    "server",
)

_SECRET_KEY_PARTS = ("password", "secret", "token", "webhook_url", "api_key")


def _normalize_text(value: Any) -> str:
    raw = str(value or "").strip().lower()
    decomposed = unicodedata.normalize("NFKD", raw)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _classify_level(item: Dict[str, Any]) -> str:
    cat = _normalize_text(item.get("category"))
    msg = _normalize_text(item.get("message"))
    if any(k in cat for k in ("error", "crash", "fail", "fallo")) or any(
        k in msg for k in ("error", "fallo", "bloquead", "crash", "oom", "exception", "timeout")
    ):
        return "error"
    if any(k in msg for k in ("aviso", "warn", "reinicio", "expulsad", "banead", "deteniendo", "alerta")):
        return "warning"
    if any(k in msg for k in ("correcto", "exito", "creada", "guardad", "actualizad", "sincronizad", "completad")):
        return "success"
    return "info"


def _matches_category(item: Dict[str, Any], category: str) -> bool:
    if not category or category == "all":
        return True

    cat = _normalize_text(item.get("category"))
    msg = _normalize_text(item.get("message"))

    if category == "players":
        return any(k in cat for k in ("jugador", "player", "superviviente", "tribu")) or any(
            k in msg for k in ("jugador", "superviviente", "kick", "ban", "unban", "expulsad", "banead")
        )
    if category == "errors":
        return (
            any(k in cat for k in ("error", "fail", "fallo", "crash", "alerta"))
            or ("seguridad" in cat and any(k in msg for k in ("fallo", "bloquead", "inval", "denegad", "error")))
            or any(k in msg for k in ("error", "fallo", "bloquead", "crash", "oom", "exception", "timeout"))
        )
    if category == "config":
        return any(
            k in cat
            for k in ("config", "ajuste", "webhook", "mod", "archivo", "file", "setting", "seguridad")
        )
    if category == "backups":
        return any(k in cat for k in ("backup", "respaldo", "copia", "restore", "restaura")) or any(
            k in msg for k in ("backup", "respaldo", "copia creada", "copia restaurada", "copia eliminada")
        )
    if category == "tasks":
        return any(k in cat for k in ("tarea", "task", "schedule", "horario", "automati", "cron", "wipe")) or any(
            k in msg for k in ("dino wipe", "destroywilddinos", "programad", "automatica", "horario")
        )
    if category == "server":
        return any(
            k in cat
            for k in ("servidor", "server", "ark", "instalaci", "consola", "console", "cluster", "sistema", "system", "power", "rcon")
        )
    return True


def _sanitize_entry(item: Dict[str, Any]) -> Dict[str, Any]:
    clean: Dict[str, Any] = {}
    for key, value in item.items():
        if any(part in str(key).lower() for part in _SECRET_KEY_PARTS):
            continue
        clean[key] = value
    clean["level"] = _classify_level(clean)
    return clean


@router.get("")
async def api_activity(
    category: Optional[str] = Query(default=None, description="Filtrar por categoría: players, errors, config, backups, tasks, server o all"),
    search: Optional[str] = Query(default=None, max_length=200, description="Texto libre para buscar en categoría, mensaje, usuario o fecha"),
    q: Optional[str] = Query(default=None, max_length=200, description="Alias de search"),
    limit: int = Query(default=200, ge=1, le=1000, description="Máximo de eventos devueltos"),
):
    """Retorna el historial de eventos de auditoría con filtros opcionales por categoría y texto."""
    normalized_cat = _normalize_text(category) if category else "all"
    if normalized_cat not in ALLOWED_CATEGORIES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Categoría inválida. Valores permitidos: {', '.join(ALLOWED_CATEGORIES)}.",
        )

    raw_search = (search if search is not None else q) or ""
    normalized_search = _normalize_text(raw_search)

    all_logs = activity_manager.get_recent()
    filtered: List[Dict[str, Any]] = []

    for item in all_logs:
        if not isinstance(item, dict):
            continue
        if not _matches_category(item, normalized_cat):
            continue
        if normalized_search:
            haystack = " ".join(
                [
                    _normalize_text(item.get("timestamp")),
                    _normalize_text(item.get("category")),
                    _normalize_text(item.get("message")),
                    _normalize_text(item.get("user")),
                ]
            )
            if normalized_search not in haystack:
                continue
        filtered.append(_sanitize_entry(item))
        if len(filtered) >= limit:
            break

    return {
        "activities": filtered,
        "total": len(filtered),
        "total_all": len(all_logs),
        "category": normalized_cat,
        "search": raw_search.strip(),
        "limit": limit,
        "categories": list(ALLOWED_CATEGORIES),
    }


@router.get("/download")
async def api_activity_download():
    """Descarga el registro completo de auditoría de los últimos 7 días en formato JSON."""
    logs = [_sanitize_entry(item) for item in activity_manager.get_recent() if isinstance(item, dict)]
    content = json.dumps(logs, indent=2, ensure_ascii=False)
    filename = f"auditoria_ark_{time.strftime('%Y%m%d_%H%M%S')}.json"
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.delete("")
async def api_activity_clear():
    """Limpia el historial de auditoría persistido."""
    cleared = activity_manager.clear()
    return {"success": True, "cleared": cleared}
