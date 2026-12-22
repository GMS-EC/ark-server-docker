from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from app.core.activity_manager import activity_manager
from app.core.backup_manager import backup_manager
from app.core.instance_context import get_current_instance_id
from app.core.security import require_auth

router = APIRouter(tags=["backups"])


class BackupCreateRequest(BaseModel):
    name: Optional[str] = None


class BackupRestoreRequest(BaseModel):
    filename: str


@router.get("/api/backups", dependencies=[Depends(require_auth)])
async def api_backups_list():
    """Lista respaldos existentes y la política de respaldo automático de la instancia activa."""
    instance_id = get_current_instance_id()
    return {
        "instance_id": instance_id,
        "backups": backup_manager.list_backups(),
        "policy": backup_manager.get_policy(instance_id=instance_id),
    }


@router.get("/api/backups/policy", dependencies=[Depends(require_auth)])
async def api_get_backup_policy():
    """Devuelve la política de respaldos programados (incluyendo pre/post y espera) desde SQLite."""
    instance_id = get_current_instance_id()
    return backup_manager.get_policy(instance_id=instance_id)


@router.post("/api/backups/policy", dependencies=[Depends(require_auth)])
async def api_save_backup_policy(payload: Dict[str, Any]):
    """Valida y persiste en SQLite la política de respaldos programados para la instancia activa."""
    instance_id = get_current_instance_id()
    try:
        saved = backup_manager.save_policy(payload, instance_id=instance_id)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    activity_manager.log(
        "Backups",
        f"Política de respaldos automáticos actualizada en '{instance_id}'",
    )
    return {
        "success": True,
        "instance_id": instance_id,
        "policy": saved,
    }


@router.post("/api/backups/create", dependencies=[Depends(require_auth)])
async def api_backup_create(req: BackupCreateRequest):
    """Crea un respaldo manual (no aplica hooks de respaldo programado)."""
    instance_id = get_current_instance_id()
    res = await backup_manager.create_backup(req.name, instance_id=instance_id)
    if res.get("success"):
        activity_manager.log("Backups", f"Copia creada: {res.get('filename')}")
    return res


@router.post("/api/backups/restore", dependencies=[Depends(require_auth)])
async def api_backup_restore(req: BackupRestoreRequest):
    res = await backup_manager.restore_backup(req.filename)
    activity_manager.log("Backups", f"Copia restaurada: {req.filename}")
    return res


@router.post("/api/backups/delete", dependencies=[Depends(require_auth)])
async def api_backup_delete(req: BackupRestoreRequest):
    ok = backup_manager.delete_backup(req.filename)
    activity_manager.log("Backups", f"Copia eliminada: {req.filename}")
    return {"success": ok}


@router.get("/api/backups/download/{filename}", dependencies=[Depends(require_auth)])
async def api_backup_download(filename: str):
    path = backup_manager.get_backup_path(filename)
    if not path:
        raise HTTPException(status_code=404, detail="Archivo no encontrado")
    return FileResponse(path=str(path), filename=filename, media_type="application/gzip")
