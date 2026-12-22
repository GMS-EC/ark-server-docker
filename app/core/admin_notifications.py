"""Notificaciones administrativas por Telegram y SMTP con historial en SQLite (E3)."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Tuple

import httpx

from app.core.mailer import mailer

logger = logging.getLogger("arkmanager.notifications")

TELEGRAM_META_KEY = "admin_telegram_config"

DEFAULT_TELEGRAM_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "bot_token": "",
    "chat_id": "",
    "notify_crashes": True,
    "notify_security": True,
}


class AdminNotificationsService:
    """Gestiona Telegram + SMTP e historial unificado en `notification_logs`."""

    def _get_db(self):
        from app.core.database import db
        return db

    def get_telegram_raw_config(self) -> Dict[str, Any]:
        db_obj = self._get_db()
        stored = {}
        try:
            if db_obj._initialized or db_obj.db_path.exists():
                val = db_obj.get_meta_json(TELEGRAM_META_KEY, default={})
                if isinstance(val, dict):
                    stored = val
        except Exception as exc:
            logger.debug("No se pudo leer configuración Telegram: %s", exc)

        cfg = dict(DEFAULT_TELEGRAM_CONFIG)
        cfg.update(stored)
        raw_tok = str(cfg.get("bot_token") or "")
        if raw_tok:
            try:
                cfg["bot_token"] = db_obj.decrypt_value(raw_tok)
            except Exception:
                cfg["bot_token"] = ""
        cfg["enabled"] = bool(cfg.get("enabled", False))
        cfg["notify_crashes"] = bool(cfg.get("notify_crashes", True))
        cfg["notify_security"] = bool(cfg.get("notify_security", True))
        return cfg

    def get_telegram_public_config(self) -> Dict[str, Any]:
        cfg = self.get_telegram_raw_config()
        return {
            "enabled": cfg["enabled"],
            "chat_id": cfg["chat_id"],
            "notify_crashes": cfg["notify_crashes"],
            "notify_security": cfg["notify_security"],
            "has_bot_token": bool(cfg.get("bot_token")),
        }

    def save_telegram_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        db_obj = self._get_db()
        current = self.get_telegram_raw_config()

        new_tok = payload.get("bot_token")
        if new_tok is None or str(new_tok).strip() == "":
            plain_tok = current.get("bot_token", "")
        else:
            plain_tok = str(new_tok).strip()

        to_store = {
            "enabled": bool(payload.get("enabled", current["enabled"])),
            "bot_token": db_obj.encrypt_value(plain_tok) if plain_tok else "",
            "chat_id": str(payload.get("chat_id", current["chat_id"]) or "").strip(),
            "notify_crashes": bool(payload.get("notify_crashes", current["notify_crashes"])),
            "notify_security": bool(payload.get("notify_security", current["notify_security"])),
        }
        db_obj.set_meta_json(TELEGRAM_META_KEY, to_store)
        return self.get_telegram_public_config()

    async def send_telegram(self, text: str, force: bool = False) -> Tuple[bool, str, str]:
        cfg = self.get_telegram_raw_config()
        chat_id = str(cfg.get("chat_id") or "").strip()
        if not force and not cfg.get("enabled"):
            return False, "Telegram está deshabilitado.", chat_id
        bot_token = str(cfg.get("bot_token") or "").strip()
        if not bot_token or not chat_id:
            return False, "Falta Bot Token o Chat ID de Telegram.", chat_id

        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                res = await client.post(url, json={"chat_id": chat_id, "text": text})
            if res.status_code == 200:
                return True, "", chat_id
            detail = ""
            try:
                body = res.json()
                detail = str(body.get("description") or "")
            except Exception:
                detail = res.text[:200]
            return False, f"Telegram HTTP {res.status_code}: {detail}".strip(), chat_id
        except Exception as exc:
            return False, str(exc), chat_id

    async def send_test_smtp(self, recipient: str = "") -> Dict[str, Any]:
        subject = "[ARK Server Manager] Correo de prueba SMTP"
        body = "Esta es una notificación de prueba enviada desde ARK Server Manager (SMTP)."
        ok, err, to_addr = await mailer.send_email(subject=subject, body=body, recipient=recipient, force=True)
        self._get_db().append_notification_log(
            channel="smtp",
            recipient=to_addr,
            subject=subject,
            message=body,
            status="sent" if ok else "failed",
            error=err,
        )
        return {"success": ok, "error": err, "recipient": to_addr}

    async def send_test_telegram(self) -> Dict[str, Any]:
        subject = "Prueba Telegram"
        body = "🔔 [ARK Server Manager] Notificación de prueba de Telegram recibida correctamente."
        ok, err, chat_id = await self.send_telegram(body, force=True)
        self._get_db().append_notification_log(
            channel="telegram",
            recipient=chat_id,
            subject=subject,
            message=body,
            status="sent" if ok else "failed",
            error=err,
        )
        return {"success": ok, "error": err, "chat_id": chat_id}

    async def notify_admin(self, subject: str, message: str) -> Dict[str, Any]:
        results: Dict[str, Any] = {}
        smtp_cfg = mailer.get_raw_config()
        if smtp_cfg.get("enabled"):
            ok, err, to_addr = await mailer.send_email(subject=subject, body=message, force=False)
            self._get_db().append_notification_log(
                channel="smtp",
                recipient=to_addr,
                subject=subject,
                message=message,
                status="sent" if ok else "failed",
                error=err,
            )
            results["smtp"] = {"success": ok, "error": err}

        tg_cfg = self.get_telegram_raw_config()
        if tg_cfg.get("enabled"):
            ok, err, chat_id = await self.send_telegram(f"{subject}\n\n{message}", force=False)
            self._get_db().append_notification_log(
                channel="telegram",
                recipient=chat_id,
                subject=subject,
                message=message,
                status="sent" if ok else "failed",
                error=err,
            )
            results["telegram"] = {"success": ok, "error": err}
        return results

    def list_logs(self, limit: int = 100) -> List[Dict[str, Any]]:
        return self._get_db().list_notification_logs(limit=limit)

    def clear_logs(self) -> int:
        return self._get_db().clear_notification_logs()


admin_notifications = AdminNotificationsService()
