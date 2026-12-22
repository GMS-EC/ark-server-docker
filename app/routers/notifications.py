"""Router de notificaciones administrativas: SMTP, Telegram e historial (E3)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.core.activity_manager import activity_manager
from app.core.admin_notifications import admin_notifications
from app.core.mailer import mailer
from app.core.security import require_auth

router = APIRouter(
    prefix="/api/notifications",
    tags=["notifications"],
    dependencies=[Depends(require_auth)],
)


class SmtpConfigPayload(BaseModel):
    enabled: bool = False
    host: str = Field(default="", max_length=255)
    port: int = Field(default=587, ge=1, le=65535)
    username: str = Field(default="", max_length=255)
    password: Optional[str] = Field(default=None, max_length=512)
    from_email: str = Field(default="", max_length=255)
    to_email: str = Field(default="", max_length=255)
    use_tls: bool = True
    use_ssl: bool = False


class SmtpTestPayload(BaseModel):
    recipient: Optional[str] = Field(default="", max_length=255)


class TelegramConfigPayload(BaseModel):
    enabled: bool = False
    bot_token: Optional[str] = Field(default=None, max_length=512)
    chat_id: str = Field(default="", max_length=128)
    notify_crashes: bool = True
    notify_security: bool = True


@router.get("/config")
async def api_get_notifications_config():
    return {
        "smtp": mailer.get_public_config(),
        "telegram": admin_notifications.get_telegram_public_config(),
    }


@router.post("/smtp")
async def api_save_smtp_config(payload: SmtpConfigPayload):
    try:
        saved = mailer.save_config(payload.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    activity_manager.log("Notificaciones", f"Configuración SMTP actualizada (activo={saved['enabled']})")
    return {"success": True, "smtp": saved}


@router.post("/smtp/test")
async def api_test_smtp(payload: Optional[SmtpTestPayload] = None):
    recipient = (payload.recipient if payload else "") or ""
    res = await admin_notifications.send_test_smtp(recipient=recipient)
    return res


@router.post("/telegram")
async def api_save_telegram_config(payload: TelegramConfigPayload):
    saved = admin_notifications.save_telegram_config(payload.model_dump())
    activity_manager.log("Notificaciones", f"Configuración Telegram actualizada (activo={saved['enabled']})")
    return {"success": True, "telegram": saved}


@router.post("/telegram/test")
async def api_test_telegram():
    return await admin_notifications.send_test_telegram()


@router.get("/logs")
async def api_get_notification_logs(limit: int = Query(default=100, ge=1, le=500)):
    logs = admin_notifications.list_logs(limit=limit)
    return {"logs": logs, "count": len(logs)}


@router.delete("/logs")
async def api_clear_notification_logs():
    deleted = admin_notifications.clear_logs()
    activity_manager.log("Notificaciones", f"Historial de notificaciones limpiado ({deleted} registros)")
    return {"success": True, "deleted": deleted}
