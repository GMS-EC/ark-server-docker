"""Servicio SMTP de correo para notificaciones de administrador (E3)."""

from __future__ import annotations

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Any, Dict, Tuple

logger = logging.getLogger("arkmanager.mailer")

SMTP_META_KEY = "admin_smtp_config"

DEFAULT_SMTP_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "host": "",
    "port": 587,
    "username": "",
    "password": "",
    "from_email": "",
    "to_email": "",
    "use_tls": True,
    "use_ssl": False,
}


class MailerService:
    """Gestiona configuración SMTP cifrada en SQLite (enc1$) y envío de correos."""

    def _get_db(self):
        from app.core.database import db
        return db

    def get_raw_config(self) -> Dict[str, Any]:
        db_obj = self._get_db()
        stored = {}
        try:
            if db_obj._initialized or db_obj.db_path.exists():
                val = db_obj.get_meta_json(SMTP_META_KEY, default={})
                if isinstance(val, dict):
                    stored = val
        except Exception as exc:
            logger.debug("No se pudo leer configuración SMTP: %s", exc)

        cfg = dict(DEFAULT_SMTP_CONFIG)
        cfg.update(stored)
        raw_pwd = str(cfg.get("password") or "")
        if raw_pwd:
            try:
                cfg["password"] = db_obj.decrypt_value(raw_pwd)
            except Exception:
                cfg["password"] = ""
        cfg["port"] = int(cfg.get("port") or 587)
        cfg["enabled"] = bool(cfg.get("enabled", False))
        cfg["use_tls"] = bool(cfg.get("use_tls", True))
        cfg["use_ssl"] = bool(cfg.get("use_ssl", False))
        return cfg

    def get_public_config(self) -> Dict[str, Any]:
        cfg = self.get_raw_config()
        has_password = bool(cfg.get("password"))
        return {
            "enabled": cfg["enabled"],
            "host": cfg["host"],
            "port": cfg["port"],
            "username": cfg["username"],
            "from_email": cfg["from_email"],
            "to_email": cfg["to_email"],
            "use_tls": cfg["use_tls"],
            "use_ssl": cfg["use_ssl"],
            "has_password": has_password,
        }

    def save_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        db_obj = self._get_db()
        current = self.get_raw_config()

        new_pwd = payload.get("password")
        if new_pwd is None or str(new_pwd) == "":
            plain_pwd = current.get("password", "")
        else:
            plain_pwd = str(new_pwd)

        port_val = int(payload.get("port", current["port"]) or 587)
        if port_val < 1 or port_val > 65535:
            raise ValueError("El puerto SMTP debe estar entre 1 y 65535.")

        to_store = {
            "enabled": bool(payload.get("enabled", current["enabled"])),
            "host": str(payload.get("host", current["host"]) or "").strip(),
            "port": port_val,
            "username": str(payload.get("username", current["username"]) or "").strip(),
            "password": db_obj.encrypt_value(plain_pwd) if plain_pwd else "",
            "from_email": str(payload.get("from_email", current["from_email"]) or "").strip(),
            "to_email": str(payload.get("to_email", current["to_email"]) or "").strip(),
            "use_tls": bool(payload.get("use_tls", current["use_tls"])),
            "use_ssl": bool(payload.get("use_ssl", current["use_ssl"])),
        }
        db_obj.set_meta_json(SMTP_META_KEY, to_store)
        return self.get_public_config()

    def _send_sync(self, cfg: Dict[str, Any], recipient: str, subject: str, body: str) -> Tuple[bool, str]:
        host = str(cfg.get("host") or "").strip()
        if not host:
            return False, "El servidor SMTP (host) no está configurado."
        to_addr = str(recipient or cfg.get("to_email") or "").strip()
        if not to_addr:
            return False, "Debes indicar un correo destinatario."
        from_addr = str(cfg.get("from_email") or cfg.get("username") or "ark-manager@localhost").strip()
        port = int(cfg.get("port") or 587)
        username = str(cfg.get("username") or "").strip()
        password = str(cfg.get("password") or "")
        use_ssl = bool(cfg.get("use_ssl", False)) or port == 465
        use_tls = bool(cfg.get("use_tls", True)) and not use_ssl

        msg = EmailMessage()
        msg["From"] = from_addr
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg.set_content(body)

        try:
            if use_ssl:
                with smtplib.SMTP_SSL(host, port, timeout=10) as server:
                    if username and password:
                        server.login(username, password)
                    server.send_message(msg)
            else:
                with smtplib.SMTP(host, port, timeout=10) as server:
                    server.ehlo()
                    if use_tls:
                        server.starttls()
                        server.ehlo()
                    if username and password:
                        server.login(username, password)
                    server.send_message(msg)
            return True, ""
        except Exception as exc:
            return False, str(exc)

    async def send_email(
        self,
        subject: str,
        body: str,
        recipient: str = "",
        force: bool = False,
    ) -> Tuple[bool, str, str]:
        cfg = self.get_raw_config()
        to_addr = str(recipient or cfg.get("to_email") or "").strip()
        if not force and not cfg.get("enabled"):
            return False, "SMTP está deshabilitado.", to_addr
        ok, err = await asyncio.to_thread(self._send_sync, cfg, to_addr, subject, body)
        return ok, err, to_addr


mailer = MailerService()
