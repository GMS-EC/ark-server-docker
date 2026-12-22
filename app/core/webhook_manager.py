import os
import httpx
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any, Tuple

from app.config import settings

logger = logging.getLogger("arkserver.webhooks")

_WEBHOOK_SECRET_PARTS: Tuple[str, ...] = ("secret", "token", "password", "api_key", "webhook_url")


def _is_webhook_secret_key(key: str) -> bool:
    low = str(key or "").strip().lower()
    return any(part in low for part in _WEBHOOK_SECRET_PARTS)


class WebhookManager:
    """Envía embeds a Discord (ES/EN) con filtro de eventos y persistencia SQLite cifrada."""
    def __init__(self, instance_id: str = "main"):
        self.instance_id: str = str(instance_id or "main")
        self.client = httpx.AsyncClient(timeout=6.0)

    def _get_db_if_ready(self) -> Optional[Any]:
        try:
            from app.core.database import db
        except Exception:
            return None
        if db._initialized or db.db_path.exists():
            return db
        return None

    def _ensure_instance_exists(self, db_obj: Any, instance_id: str) -> None:
        """Garantiza la FK webhooks.instance_id -> instances(id) antes de escribir."""
        iid = str(instance_id or "main")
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

    def get_config(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Lee la configuración de webhook desde SQLite (descifrando URL/secretos enc1$), con fallback seguro."""
        iid = str(instance_id or self.instance_id)
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                stored = db_obj.get_webhook(iid)
                if isinstance(stored, dict):
                    from app.core.database import ENC_PREFIX

                    result = dict(stored)
                    for key, val in list(result.items()):
                        if isinstance(val, str) and val.startswith(ENC_PREFIX):
                            result[key] = db_obj.decrypt_value(val)
                    result.setdefault("instance_id", iid)
                    result.setdefault("url", "")
                    result.setdefault("enabled", bool(result.get("url")))
                    result.setdefault("language", "es")
                    if not isinstance(result.get("events"), dict):
                        result["events"] = {}
                    return result
            except Exception as exc:
                logger.debug(f"Error leyendo webhook desde SQLite: {exc}")

        # Fallback seguro a runtime_config / variables de entorno
        fallback_url = (
            settings.runtime_config.get("discord_webhook_url", "")
            or os.getenv("DISCORD_WEBHOOK_URL", "")
        )
        fallback_lang = (
            settings.runtime_config.get("discord_language")
            or os.getenv("DISCORD_LANGUAGE", "es")
        ).lower()
        fallback_events = settings.runtime_config.get("discord_events")
        return {
            "instance_id": iid,
            "url": str(fallback_url or ""),
            "enabled": bool(fallback_url),
            "language": fallback_lang,
            "events": dict(fallback_events) if isinstance(fallback_events, dict) else {},
        }

    def save_config(self, config: Dict[str, Any], instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Persiste la configuración de webhook en SQLite cifrando URL y secretos con enc1$."""
        iid = str(instance_id or self.instance_id)
        from app.core.database import db

        self._ensure_instance_exists(db, iid)

        payload: Dict[str, Any] = {}
        raw_url = str(config.get("url") or config.get("discord_webhook_url") or "").strip()
        payload["url"] = raw_url
        payload["enabled"] = bool(config.get("enabled", bool(raw_url)))
        payload["language"] = str(config.get("language") or config.get("discord_language") or "es").strip().lower()
        events = config.get("events") if "events" in config else config.get("discord_events")
        payload["events"] = dict(events) if isinstance(events, dict) else {}

        for key, val in config.items():
            if key in ("url", "discord_webhook_url", "enabled", "language", "discord_language", "events", "discord_events", "instance_id"):
                continue
            if _is_webhook_secret_key(key) and isinstance(val, str) and val.strip():
                payload[key] = db.encrypt_value(val)
            else:
                payload[key] = val

        db.save_webhook(iid, payload)
        return self.get_config(iid)

    def delete_config(self, instance_id: Optional[str] = None) -> bool:
        """Elimina la configuración de webhook de una instancia en SQLite."""
        iid = str(instance_id or self.instance_id)
        from app.core.database import db
        return db.delete_webhook(iid)

    def _get_lang(self, instance_id: Optional[str] = None) -> str:
        cfg = self.get_config(instance_id)
        return str(cfg.get("language") or os.getenv("DISCORD_LANGUAGE", "es")).lower()

    def is_event_enabled(self, event_type: str, instance_id: Optional[str] = None) -> bool:
        """Comprueba si el usuario tiene habilitado este tipo de notificación en el panel."""
        cfg = self.get_config(instance_id)
        events = cfg.get("events")
        if not isinstance(events, dict) or not events:
            # Valores por defecto
            return True

        mapping = {
            "START": "start",
            "STARTING": "starting",
            "SHUTDOWN": "shutdown",
            "SHUTDOWN_WARN": "shutdown_warn",
            "BACKUP_OK": "backup",
            "BACKUP_FAIL": "backup",
            "RESTART": "restart",
            "WILD_DINOS_WIPED": "dino_wipe",
            "RESTORE_OK": "backup",
            "PLAYER_JOIN": "players",
            "PLAYER_LEAVE": "players",
            "TEST": "test"
        }
        event_key = mapping.get(event_type, "other")
        if event_key == "test":
            return True
        return bool(events.get(event_key, True))

    async def send_discord_embed(
        self,
        event_type: str,
        custom_description: Optional[str] = None,
        instance_id: Optional[str] = None,
    ) -> bool:
        cfg = self.get_config(instance_id)
        webhook_url = str(cfg.get("url") or "").strip() or os.getenv("DISCORD_WEBHOOK_URL", "")
        if not webhook_url or not cfg.get("enabled", True):
            return False

        if not self.is_event_enabled(event_type, instance_id=instance_id):
            logger.debug(f"Notificación de Discord para evento {event_type} deshabilitada por configuración del usuario.")
            return True

        lang = self._get_lang(instance_id=instance_id)
        color = 3447003
        title = "ℹ️ Notificación de ARK"
        status_text = "🟢 Online"

        if event_type == "STARTING":
            color = 15844367  # Yellow (#F1C40F)
            status_text = "⏳ Cargando / Starting"
            title = "⏳ Starting ARK Server" if lang == "en" else "⏳ Cargando Servidor de ARK"
            desc = custom_description or ("ARK server process started. Loading map and mods into memory..." if lang == "en" else "Proceso de ARK iniciado. Cargando mapa y mods en memoria...")
        elif event_type == "START":
            color = 3066993  # Green (#2ECC71)
            status_text = "🟢 Online"
            title = "🚀 ARK Server 100% Online" if lang == "en" else "🚀 Servidor de ARK Online"
            desc = custom_description or ("Server load complete! ARK server is 100% online and ready for players." if lang == "en" else "¡Carga completada! El servidor está 100% Online y disponible para jugar.")
        elif event_type == "SHUTDOWN_WARN":
            color = 15844367
            status_text = "⚠️ Programado / Scheduled"
            title = "⚠️ Scheduled Shutdown Warning" if lang == "en" else "⚠️ Aviso de Apagado Programado"
            desc = custom_description or ("Server will save and shut down soon according to schedule." if lang == "en" else "El servidor se guardará y apagará pronto según el horario programado.")
        elif event_type == "SHUTDOWN":
            color = 15158332  # Red (#E74C3C)
            status_text = "🔴 Offline"
            title = "🛑 ARK Server Offline" if lang == "en" else "🛑 Servidor de ARK Apagado"
            desc = custom_description or ("The server has shut down successfully." if lang == "en" else "El servidor se ha apagado correctamente.")
        elif event_type == "BACKUP_OK":
            color = 3447003  # Blue (#3498DB)
            status_text = "📦 Backup OK"
            title = "📦 Backup Created Successfully" if lang == "en" else "📦 Copia de Seguridad Completada"
            desc = custom_description or ("Backup completed successfully." if lang == "en" else "Copia de seguridad completada con éxito.")
        elif event_type == "BACKUP_FAIL":
            color = 15158332
            status_text = "⚠️ Backup Error"
            title = "⚠️ Backup Creation Failed" if lang == "en" else "⚠️ Fallo en Copia de Seguridad"
            desc = custom_description or ("Backup creation failed." if lang == "en" else "Falló la creación de la copia de seguridad.")
        elif event_type == "RESTART":
            color = 10181046  # Purple (#9B59B6)
            status_text = "🔄 Reiniciando / Restarting"
            title = "🔄 Server Restart Sequence" if lang == "en" else "🔄 Secuencia de Reinicio Programado"
            desc = custom_description or ("Server restart sequence initiated with in-game warnings." if lang == "en" else "Secuencia de reinicio iniciada con avisos in-game.")
        elif event_type == "WILD_DINOS_WIPED":
            color = 15105570  # Orange (#E67E22)
            status_text = "🦕 Dino Wipe"
            title = "🦕 Wild Dinos Wiped" if lang == "en" else "🦕 Repoblación de Dinos Salvajes"
            desc = custom_description or ("Wild dino population was wiped for fresh repopulation. Tamed dinos are safe." if lang == "en" else "Se reinició la fauna salvaje para repoblación limpia. Los dinos domesticados están a salvo.")
        elif event_type == "RESTORE_OK":
            color = 3066993
            status_text = "🔄 Restore OK"
            title = "🔄 Server Restored Successfully" if lang == "en" else "🔄 Servidor Restaurado con Éxito"
            desc = custom_description or ("Server save successfully restored from backup." if lang == "en" else "Servidor de ARK restaurado exitosamente desde la copia.")
        elif event_type == "PLAYER_JOIN":
            color = 3066993
            status_text = "👤 Superviviente / Player Joined"
            title = "👤 Player Connected" if lang == "en" else "👤 Superviviente Conectado"
            desc = custom_description or "Un superviviente se ha unido a la partida."
        elif event_type == "PLAYER_LEAVE":
            color = 9807270
            status_text = "👋 Superviviente / Player Left"
            title = "👋 Player Disconnected" if lang == "en" else "👋 Superviviente Desconectado"
            desc = custom_description or "Un superviviente ha salido de la partida."
        elif event_type == "TEST":
            color = 5814783  # Teal (#58B1FF)
            status_text = "🧪 Test / Prueba"
            title = "🧪 Discord Webhook Test" if lang == "en" else "🧪 Prueba de Webhook de Discord"
            desc = custom_description or ("This is a test notification sent from the ARK Server Manager web panel." if lang == "en" else "Esta es una notificación de prueba enviada exitosamente desde el panel web de ARK Server Manager.")
        else:
            desc = custom_description or "Evento de servidor"

        session_name = settings.session_name
        world = settings.world
        timestamp_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

        payload = {
            "username": f"{session_name} - ARK Server",
            "avatar_url": "https://raw.githubusercontent.com/GMS-EC/ark-server-docker/main/Documents/logo.png",
            "embeds": [{
                "title": title,
                "description": desc,
                "color": color,
                "fields": [
                    {"name": "🎮 Servidor", "value": f"`{session_name}`", "inline": True},
                    {"name": "🗺️ Mapa", "value": f"`{world}`", "inline": True},
                    {"name": "📊 Estado", "value": status_text, "inline": True}
                ],
                "footer": {
                    "text": "ARK: Survival Evolved • ARK Server Manager",
                    "icon_url": "https://raw.githubusercontent.com/GMS-EC/ark-server-docker/main/Documents/logo.png"
                },
                "timestamp": timestamp_iso
            }]
        }

        try:
            resp = await self.client.post(webhook_url, json=payload)
            return resp.status_code in (200, 204)
        except Exception as e:
            logger.debug(f"Error enviando webhook a Discord: {e}")
            return False

    async def notify_server_status(self, is_online: bool):
        await self.send_discord_embed("START" if is_online else "SHUTDOWN")

    async def notify_starting(self):
        await self.send_discord_embed("STARTING")

    async def notify_backup(self, filename: str, size_mb: float):
        lang = self._get_lang()
        msg = f"Backup `{filename}` ({size_mb} MB) completed successfully." if lang == "en" else f"Copia de seguridad `{filename}` ({size_mb} MB) completada exitosamente."
        await self.send_discord_embed("BACKUP_OK", msg)

    async def notify_backup_fail(self, error: str):
        lang = self._get_lang()
        msg = f"Backup failed: {error}" if lang == "en" else f"Error al generar respaldo: {error}"
        await self.send_discord_embed("BACKUP_FAIL", msg)

    notify_backup_failed = notify_backup_fail

    async def notify_restore(self, filename: str):
        lang = self._get_lang()
        msg = f"Server save successfully restored from `{filename}`." if lang == "en" else f"Servidor de ARK restaurado exitosamente desde `{filename}`."
        await self.send_discord_embed("RESTORE_OK", msg)

    async def notify_shutdown_warn(self, minutes_left: int):
        lang = self._get_lang()
        msg = f"Automatic scheduled shutdown in {minutes_left} minutes. Save your belongings!" if lang == "en" else f"Apagado automático programado en {minutes_left} minutos. ¡Guarda tus pertenencias!"
        await self.send_discord_embed("SHUTDOWN_WARN", msg)

    async def notify_restart(self, interval_hours: int):
        lang = self._get_lang()
        msg = f"Scheduled restart (every {interval_hours}h) initiated. 5 minutes in-game warning countdown." if lang == "en" else f"Reinicio periódico (cada {interval_hours}h) iniciado. Cuenta atrás de 5 minutos con avisos in-game."
        await self.send_discord_embed("RESTART", msg)

    async def notify_dino_wipe(self):
        await self.send_discord_embed("WILD_DINOS_WIPED")

webhook_manager = WebhookManager()
