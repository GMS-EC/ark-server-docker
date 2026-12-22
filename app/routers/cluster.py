import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import psutil
from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from app.config import settings
from app.core.activity_manager import activity_manager
from app.core.cluster_manager import cluster_manager
from app.core.metrics_manager import metrics_manager
from app.core.player_manager import player_manager
from app.core.rbac_manager import WILDCARD_PERMISSION, rbac_manager
from app.core.security import require_auth

router = APIRouter(
    prefix="/api/cluster",
    tags=["cluster"],
    dependencies=[Depends(require_auth)],
)

system_router = APIRouter(
    prefix="/api/system",
    tags=["system"],
    dependencies=[Depends(require_auth)],
)

_SAFE_INSTANCE_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
_SAFE_ALT_SAVE_RE = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
_SECRET_KEY_PARTS = ("password", "secret", "token", "webhook", "api_key")


class ClusterInstanceCreateRequest(BaseModel):
    name: str
    map: str
    session_name: Optional[str] = None
    server_port: Optional[int] = Field(default=None, ge=1, le=65535)
    query_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rcon_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rcon_password: Optional[str] = None
    server_password: Optional[str] = None
    max_players: Optional[int] = Field(default=None, ge=1, le=500)
    alt_save_dir: Optional[str] = None
    public_address: Optional[str] = Field(default=None, max_length=255)
    public_game_address: Optional[str] = Field(default=None, max_length=255)


class ClusterInstanceUpdateRequest(BaseModel):
    name: Optional[str] = None
    session_name: Optional[str] = None
    server_password: Optional[str] = None
    rcon_password: Optional[str] = None
    max_players: Optional[int] = Field(default=None, ge=1, le=500)
    enabled: Optional[bool] = None
    server_port: Optional[int] = Field(default=None, ge=1, le=65535)
    query_port: Optional[int] = Field(default=None, ge=1, le=65535)
    rcon_port: Optional[int] = Field(default=None, ge=1, le=65535)
    public_address: Optional[str] = Field(default=None, max_length=255)
    public_game_address: Optional[str] = Field(default=None, max_length=255)


class ClusterRatesSyncRequest(BaseModel):
    rates: Dict[str, Any]


def _validate_instance_id(instance_id: str) -> str:
    cleaned = (instance_id or "").strip()
    if not _SAFE_INSTANCE_ID_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="ID de instancia inválido.",
        )
    return cleaned


def _validate_alt_save_dir(alt_save_dir: Optional[str], fallback_map: str) -> str:
    raw = (alt_save_dir or "").strip()
    if not raw:
        candidate = re.sub(r"[^a-zA-Z0-9._-]", "_", (fallback_map or "TheIsland").strip())
        return candidate[:64] or "TheIsland"

    if "/" in raw or "\\" in raw or ".." in raw or not _SAFE_ALT_SAVE_RE.match(raw):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="AltSaveDir inválido: no se permiten rutas ni '..'.",
        )
    return raw


def _validate_tribute_filename(filename: str) -> str:
    raw = (filename or "").strip()
    if not raw or "/" in raw or "\\" in raw or ".." in raw or Path(raw).name != raw:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nombre de archivo de tributo inválido.",
        )

    cluster_root = settings.cluster_dir.resolve()
    target_dir = (cluster_root / settings.cluster_id)
    base_dir = target_dir.resolve() if target_dir.exists() else cluster_root
    candidate = (base_dir / raw).resolve()
    if cluster_root not in candidate.parents:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Ruta fuera del directorio /clusters permitido.",
        )
    return raw


def _get_instance_ram_gb(inst_id: str, inst_status: str) -> float:
    if inst_status in ("OFFLINE", "INSTALLING"):
        return 0.0

    if inst_id == "main":
        try:
            metrics = metrics_manager.get_current_metrics()
            return round(float(metrics.get("ark_ram_gb", 0.0) or 0.0), 2)
        except Exception:
            return 0.0

    try:
        pid = cluster_manager.get_instance_pid(inst_id)
        if not pid:
            return 0.0
        proc = psutil.Process(pid)
        total_rss = proc.memory_info().rss
        for child in proc.children(recursive=True):
            try:
                total_rss += child.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                continue
        return round(total_rss / (1024 ** 3), 2)
    except Exception:
        return 0.0


def _get_instance_players_online(inst_id: str, inst_status: str) -> int:
    if inst_status != "RUNNING":
        return 0
    if inst_id == "main":
        try:
            online_map = getattr(player_manager, "_current_online", None) or {}
            return sum(
                1
                for steam_id, name in online_map.items()
                if steam_id and steam_id != "Desconocido" and not str(name).startswith("Error")
            )
        except Exception:
            return 0
    return 0


def _sanitize_and_enrich_instance(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Conserva las claves existentes, añade telemetría para el Hub y elimina secretos."""
    has_rcon_password = bool(raw.get("rcon_password"))
    has_server_password = bool(raw.get("server_password"))

    item: Dict[str, Any] = {}
    for key, value in raw.items():
        if any(part in key.lower() for part in _SECRET_KEY_PARTS):
            continue
        item[key] = value

    inst_id = str(item.get("id", "main"))
    inst_status = str(item.get("status") or cluster_manager.get_instance_status(inst_id))
    map_name = str(item.get("map") or settings.world)
    server_port = int(item.get("server_port") or settings.server_port)
    query_port = int(item.get("query_port") or settings.query_port)
    rcon_port = int(item.get("rcon_port") or settings.rcon_port)
    players_online = _get_instance_players_online(inst_id, inst_status)
    ram_gb = _get_instance_ram_gb(inst_id, inst_status)

    item["status"] = inst_status
    item["cluster_id"] = str(item.get("cluster_id") or settings.cluster_id)
    item["world"] = map_name
    item["server_port"] = server_port
    item["game_port"] = server_port
    item["query_port"] = query_port
    item["rcon_port"] = rcon_port
    item["ports"] = {
        "server_port": server_port,
        "query_port": query_port,
        "rcon_port": rcon_port,
    }
    item["players_online"] = players_online
    item["ram_gb"] = ram_gb
    item["has_rcon_password"] = has_rcon_password
    item["has_server_password"] = has_server_password

    return item


def _list_enriched_instances(request: Optional[Request] = None) -> List[Dict[str, Any]]:
    instances = [_sanitize_and_enrich_instance(inst) for inst in cluster_manager.list_instances()]
    if request is None:
        return instances

    actor = rbac_manager.resolve_request_actor(request)
    if actor is None or actor.get("legacy_full_access") or actor["user"].get("is_owner"):
        return instances

    accessible = rbac_manager.get_accessible_instances(int(actor["user"]["id"]))
    if WILDCARD_PERMISSION in accessible:
        return instances
    allowed_set = set(accessible)
    return [inst for inst in instances if str(inst.get("id", "")) in allowed_set]


@router.get("/status")
async def api_cluster_status(request: Request):
    instances = _list_enriched_instances(request)
    online_nodes = sum(1 for i in instances if i.get("status") == "RUNNING")
    players_online_total = sum(int(i.get("players_online", 0) or 0) for i in instances)
    total_ram_gb = round(sum(float(i.get("ram_gb", 0.0) or 0.0) for i in instances), 2)
    tributes = cluster_manager.list_cluster_tributes()
    return {
        "cluster_id": settings.cluster_id,
        "cluster_dir": str(settings.cluster_dir),
        "total_nodes": len(instances),
        "online_nodes": online_nodes,
        "tributes_count": len(tributes),
        "players_online_total": players_online_total,
        "total_ram_gb": total_ram_gb,
        "instances": instances,
    }


@router.get("/instances")
async def api_cluster_instances(request: Request):
    return {
        "instances": _list_enriched_instances(request),
        "maps": cluster_manager.get_official_maps(),
        "suggested_ports": cluster_manager.suggest_next_ports(),
        "cluster_id": settings.cluster_id,
    }


@router.post("/instances")
async def api_cluster_instance_create(req: ClusterInstanceCreateRequest):
    payload = req.model_dump()
    payload["alt_save_dir"] = _validate_alt_save_dir(payload.get("alt_save_dir"), payload.get("map", "TheIsland"))
    for addr_key in ("public_address", "public_game_address"):
        if payload.get(addr_key) is not None:
            raw_addr = str(payload[addr_key]).strip()
            if any(ch in raw_addr for ch in ("\r", "\n", "\x00", " ")):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Dirección pública (Playit.gg / Dominio) inválida: no se permiten espacios ni saltos de línea.",
                )
            payload[addr_key] = raw_addr
    res = cluster_manager.create_instance(payload)
    if res.get("success"):
        activity_manager.log("Clúster", f"Nuevo mapa añadido al clúster: {req.name} ({req.map})")
        if isinstance(res.get("instance"), dict):
            res["instance"] = _sanitize_and_enrich_instance(res["instance"])
    return res


@router.put("/instances/{instance_id}")
async def api_cluster_instance_update(instance_id: str, req: ClusterInstanceUpdateRequest):
    safe_id = _validate_instance_id(instance_id)
    update_data = req.model_dump(exclude_unset=True)
    for addr_key in ("public_address", "public_game_address"):
        if addr_key in update_data and update_data[addr_key] is not None:
            raw_addr = str(update_data[addr_key]).strip()
            if any(ch in raw_addr for ch in ("\r", "\n", "\x00", " ")):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Dirección pública (Playit.gg / Dominio) inválida: no se permiten espacios ni saltos de línea.",
                )
            update_data[addr_key] = raw_addr
    res = cluster_manager.update_instance(safe_id, update_data)
    if res.get("success"):
        activity_manager.log("Clúster", f"Instancia {safe_id} actualizada")
        if isinstance(res.get("instance"), dict):
            res["instance"] = _sanitize_and_enrich_instance(res["instance"])
    return res


@router.delete("/instances/{instance_id}")
async def api_cluster_instance_delete(instance_id: str):
    safe_id = _validate_instance_id(instance_id)
    res = cluster_manager.delete_instance(safe_id)
    if res.get("success"):
        activity_manager.log("Clúster", f"Instancia {safe_id} eliminada del clúster")
    return res


@router.post("/instances/{instance_id}/start")
async def api_cluster_instance_start(instance_id: str):
    safe_id = _validate_instance_id(instance_id)
    ok = await cluster_manager.start_instance(safe_id)
    activity_manager.log("Clúster", f"Iniciando nodo {safe_id}...")
    return {"success": ok, "status": cluster_manager.get_instance_status(safe_id)}


@router.post("/instances/{instance_id}/stop")
async def api_cluster_instance_stop(instance_id: str):
    safe_id = _validate_instance_id(instance_id)
    ok = await cluster_manager.stop_instance(safe_id)
    activity_manager.log("Clúster", f"Deteniendo nodo {safe_id}...")
    return {"success": ok, "status": cluster_manager.get_instance_status(safe_id)}


@router.post("/instances/{instance_id}/restart")
async def api_cluster_instance_restart(instance_id: str):
    safe_id = _validate_instance_id(instance_id)
    ok = await cluster_manager.restart_instance(safe_id)
    activity_manager.log("Clúster", f"Reiniciando nodo {safe_id}...")
    return {"success": ok, "status": cluster_manager.get_instance_status(safe_id)}


@router.post("/instances/{instance_id}/command")
async def api_cluster_instance_command(instance_id: str, payload: Dict[str, str]):
    safe_id = _validate_instance_id(instance_id)
    cmd = (payload.get("command") or "").strip()
    if not cmd:
        return {"success": False, "error": "Comando vacío"}
    if cluster_manager.get_instance_status(safe_id) != "RUNNING":
        return {
            "success": False,
            "error": f"El nodo '{safe_id}' no está en ejecución",
            "response": (
                f"[AVISO] El nodo '{safe_id}' está apagado o iniciando. "
                "Los comandos RCON solo están disponibles cuando está RUNNING."
            ),
        }
    resp = await cluster_manager.send_command(safe_id, cmd)
    return {"success": True, "response": resp}


@router.get("/tributes")
async def api_cluster_tributes():
    return {
        "cluster_id": settings.cluster_id,
        "tributes": cluster_manager.list_cluster_tributes(),
    }


@router.delete("/tributes/{filename}")
async def api_cluster_tribute_delete(filename: str):
    safe_name = _validate_tribute_filename(filename)
    ok = cluster_manager.delete_cluster_tribute(safe_name)
    if ok:
        activity_manager.log("Clúster", f"Archivo de tributo/obelisco eliminado: {safe_name}")
    return {"success": ok}


@router.post("/start_all")
async def api_cluster_start_all():
    activity_manager.log("Clúster", "Iniciando todos los mapas del clúster...")
    return await cluster_manager.start_all()


@router.post("/stop_all")
async def api_cluster_stop_all():
    activity_manager.log("Clúster", "Deteniendo todos los mapas del clúster...")
    return await cluster_manager.stop_all()


@router.post("/sync_rates")
async def api_cluster_sync_rates(req: ClusterRatesSyncRequest):
    res = cluster_manager.sync_rates_to_all(req.rates)
    activity_manager.log("Clúster", f"Multiplicadores sincronizados en {res.get('synced_nodes', 0)} nodos")
    return res


def _cleanup_temp_backup(tmp_path: Path) -> None:
    try:
        if tmp_path.exists():
            tmp_path.unlink()
    except Exception:
        pass


async def _download_db_backup() -> FileResponse:
    from app.core.database import db

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    filename = f"arkmanager_backup_{ts}.db"

    fd, tmp_name = tempfile.mkstemp(prefix="arkmanager_backup_", suffix=".db")
    os.close(fd)
    tmp_path = Path(tmp_name)

    try:
        db.create_backup_file(tmp_path)
    except Exception as exc:
        _cleanup_temp_backup(tmp_path)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"No se pudo generar el respaldo consistente de SQLite: {exc}",
        ) from exc

    activity_manager.log("Sistema", f"Respaldo consistente de SQLite descargado ({filename})")
    return FileResponse(
        path=str(tmp_path),
        media_type="application/x-sqlite3",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        background=BackgroundTask(_cleanup_temp_backup, tmp_path),
    )


@router.get("/db/backup")
async def api_cluster_db_backup():
    return await _download_db_backup()


@system_router.get("/db/backup")
async def api_system_db_backup():
    return await _download_db_backup()
