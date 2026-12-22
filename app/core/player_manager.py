import json
import time
import socket
import asyncio
import logging
from datetime import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional

from app.config import settings
from app.core.process_manager import process_manager
from app.core.webhook_manager import webhook_manager

logger = logging.getLogger("arkserver.players")

class PlayerManager:
    """
    Gestor de supervivientes para ARK: Survival Evolved.
    Obtiene los jugadores en línea mediante RCON (listplayers) y Steam A2S Query.
    Guarda historial persistente de conexiones, SteamIDs y tiempos de juego en SQLite (tabla `players`).
    """
    def __init__(self, instance_id: str = "main"):
        self.instance_id: str = str(instance_id or "main")
        self._history_file = settings.ark_data_dir / "ark_players.json"
        self._player_history: Dict[str, Dict[str, Any]] = {}
        self._current_online: Dict[str, str] = {}
        self._monitor_running: bool = False
        self._monitor_task: Optional[asyncio.Task] = None
        self._loaded_db_path: Optional[Path] = None
        self._rcon_fail_cooldown_until: Dict[str, float] = {}
        self._a2s_fail_cooldown_until: Dict[str, float] = {}
        self._offline_cooldown_seconds: float = 10.0
        self._load_history()

    def _get_db_if_ready(self) -> Optional[Any]:
        try:
            from app.core.database import db
        except Exception:
            return None
        if db._initialized or db.db_path.exists():
            return db
        return None

    def _ensure_instance_exists(self, db_obj: Any, instance_id: str) -> None:
        """Garantiza la FK players.instance_id -> instances(id) antes de escribir."""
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
    def _normalize_player(steam_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(data.get("steam_id") or steam_id).strip()
        raw_ts = data.get("last_timestamp") if data.get("last_timestamp") is not None else data.get("last_ts", 0)
        try:
            ts = float(raw_ts or 0)
        except Exception:
            ts = 0.0
        try:
            playtime = int(data.get("playtime_seconds") or 0)
        except Exception:
            playtime = 0

        normalized = dict(data)
        normalized["steam_id"] = sid
        normalized["name"] = str(data.get("name") or "Superviviente")
        normalized["tribe_name"] = str(data.get("tribe_name") or "")
        normalized["first_seen"] = str(data.get("first_seen") or "")
        normalized["last_seen"] = str(data.get("last_seen") or "")
        normalized["last_timestamp"] = ts
        normalized["last_ts"] = ts
        normalized["playtime_seconds"] = playtime
        normalized["banned"] = bool(data.get("banned", False))
        return normalized

    def _sync_from_db_if_needed(self) -> None:
        db_obj = self._get_db_if_ready()
        if db_obj is not None and self._loaded_db_path != db_obj.db_path:
            self._load_history()

    def reload(self, instance_id: Optional[str] = None) -> None:
        """Recarga el historial de jugadores desde SQLite (o fallback JSON si SQLite no está listo)."""
        self._load_history(instance_id=instance_id)

    def start_monitor(self):
        if not self._monitor_running:
            self._monitor_running = True
            self._monitor_task = asyncio.create_task(self._monitor_loop())

    def stop_monitor(self):
        self._monitor_running = False
        if self._monitor_task:
            self._monitor_task.cancel()

    async def _monitor_loop(self):
        while self._monitor_running:
            try:
                if process_manager.get_status() == "RUNNING":
                    current_players = await self.get_online_players()
                    new_online = {p["steam_id"]: p["name"] for p in current_players}

                    # Detectar nuevos supervivientes conectados
                    # Filtrar sólo jugadores legítimos
                    legit_online = {k: v for k, v in new_online.items() if k and k != "Desconocido" and not v.startswith("Error")}
                    for steam_id, name in legit_online.items():
                        if steam_id not in self._current_online:
                            msg = f"[ARK] 👤 Superviviente conectado: {name} (SteamID: {steam_id})"
                            await process_manager.broadcast_log(msg)
                            await webhook_manager.send_discord_embed(
                                "PLAYER_JOIN",
                                f"El superviviente **{name}** (`{steam_id}`) se ha unido a la partida."
                            )

                    # Detectar supervivientes desconectados
                    for steam_id, name in self._current_online.items():
                        if steam_id not in new_online:
                            msg = f"[ARK] 👋 Superviviente desconectado: {name} (SteamID: {steam_id})"
                            await process_manager.broadcast_log(msg)
                            await webhook_manager.send_discord_embed(
                                "PLAYER_LEAVE",
                                f"El superviviente **{name}** (`{steam_id}`) ha salido de la partida."
                            )

                    self._current_online = new_online
                else:
                    if self._current_online:
                        self._current_online.clear()
            except Exception as e:
                logger.debug(f"Error en monitor de supervivientes: {e}")

            await asyncio.sleep(10)

    def _load_history(self, instance_id: Optional[str] = None) -> None:
        iid = str(instance_id or self.instance_id or "main")
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                loaded = db_obj.load_players(iid)
                self._player_history = {
                    sid: self._normalize_player(sid, pdata)
                    for sid, pdata in loaded.items()
                    if isinstance(pdata, dict)
                }
                self._loaded_db_path = db_obj.db_path
                return
            except Exception as e:
                logger.debug(f"Error cargando historial de jugadores desde SQLite: {e}")

        # Fallback solo lectura desde JSON legado si SQLite aún no está listo
        if self._history_file.exists():
            try:
                with open(self._history_file, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                if isinstance(raw, dict):
                    self._player_history = {
                        sid: self._normalize_player(sid, pdata)
                        for sid, pdata in raw.items()
                        if isinstance(pdata, dict)
                    }
                else:
                    self._player_history = {}
            except Exception as e:
                logger.debug(f"Error cargando historial de jugadores: {e}")
                self._player_history = {}

    def _save_history(self, instance_id: Optional[str] = None) -> None:
        iid = str(instance_id or self.instance_id or "main")
        try:
            from app.core.database import db
            self._ensure_instance_exists(db, iid)
            for sid, pdata in list(self._player_history.items()):
                if not isinstance(pdata, dict):
                    continue
                normalized = self._normalize_player(sid, pdata)
                self._player_history[sid] = normalized
                db.upsert_player(iid, normalized["steam_id"], normalized)
            self._loaded_db_path = db.db_path
        except Exception as e:
            logger.debug(f"Error guardando historial de jugadores en SQLite: {e}")

    def upsert_player(
        self,
        steam_id: str,
        data: Dict[str, Any],
        instance_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Inserta o actualiza un superviviente en SQLite (garantizando FK de instance_id)."""
        self._sync_from_db_if_needed()
        iid = str(instance_id or self.instance_id or "main")
        sid = str(steam_id).strip()
        existing = self._player_history.get(sid, {}) if iid == self.instance_id else {}
        merged = dict(existing)
        merged.update(data or {})
        normalized = self._normalize_player(sid, merged)

        from app.core.database import db
        self._ensure_instance_exists(db, iid)
        db.upsert_player(iid, normalized["steam_id"], normalized)

        if iid == self.instance_id:
            self._player_history[normalized["steam_id"]] = normalized
            self._loaded_db_path = db.db_path
        return normalized

    async def get_online_players(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Devuelve la lista de jugadores conectados actualmente sin bloquear el event loop."""
        from app.core.instance_context import get_current_instance_id
        from app.core.instance_registry import instance_registry

        iid = str(instance_id or get_current_instance_id() or self.instance_id or "main")
        runtime = instance_registry.get(iid)
        if runtime is None or runtime.status != "RUNNING":
            return []

        now_mono = time.monotonic()

        # Intentar obtener vía RCON (fuente de verdad autoritativa en vivo), respetando cooldown tras fallos
        if now_mono >= self._rcon_fail_cooldown_until.get(iid, 0.0):
            self._sync_from_db_if_needed()
            players = []
            try:
                rcon_players = await runtime.rcon.list_players()
                now_str = datetime.now().strftime("%d/%m/%Y %H:%M")
                now_ts = time.time()
                history_updated = False
                for p in rcon_players:
                    name = p.get("name", "").strip()
                    steam_id = p.get("steam_id", "").strip()
                    if not name and not steam_id:
                        continue
                    # Descartar cadenas de error RCON o valores inválidos
                    if name.startswith("Error") or "Connection refused" in name or steam_id == "Desconocido":
                        continue

                    # Actualizar historial persistente
                    if steam_id and steam_id != "Desconocido":
                        if steam_id not in self._player_history:
                            self._player_history[steam_id] = self._normalize_player(
                                steam_id,
                                {
                                    "name": name or "Superviviente",
                                    "steam_id": steam_id,
                                    "tribe_name": str(p.get("tribe_name") or ""),
                                    "first_seen": now_str,
                                    "last_seen": now_str,
                                    "last_ts": now_ts,
                                    "last_timestamp": now_ts,
                                    "banned": False,
                                },
                            )
                            history_updated = True
                        else:
                            self._player_history[steam_id]["name"] = name or self._player_history[steam_id].get("name", "Superviviente")
                            if p.get("tribe_name"):
                                self._player_history[steam_id]["tribe_name"] = str(p.get("tribe_name"))
                            self._player_history[steam_id]["last_seen"] = now_str
                            self._player_history[steam_id]["last_ts"] = now_ts
                            self._player_history[steam_id]["last_timestamp"] = now_ts
                            history_updated = True

                    players.append({
                        "name": name or "Superviviente",
                        "steam_id": steam_id or "Desconocido",
                        "status": "online",
                        "last_seen": now_str
                    })

                if history_updated:
                    await asyncio.to_thread(self._save_history, iid)
                self._rcon_fail_cooldown_until.pop(iid, None)
                self._a2s_fail_cooldown_until.pop(iid, None)
                # Si RCON respondió con éxito (incluso si está vacío con 0 jugadores), es la verdad autoritativa
                return players
            except Exception as e:
                self._rcon_fail_cooldown_until[iid] = time.monotonic() + self._offline_cooldown_seconds
                logger.debug(f"RCON listplayers no disponible para '{iid}' (cooldown {self._offline_cooldown_seconds}s), intentando fallback A2S: {e}")

        # Fallback opcional: Steam A2S Query ÚNICAMENTE si RCON falló o está en cooldown (y respetando su propio cooldown)
        if time.monotonic() >= self._a2s_fail_cooldown_until.get(iid, 0.0):
            try:
                a2s_players, a2s_ok = await self._query_a2s_players(
                    host=runtime.rcon_host,
                    query_port=runtime.query_port,
                )
                if a2s_ok:
                    self._a2s_fail_cooldown_until.pop(iid, None)
                    return a2s_players
                self._a2s_fail_cooldown_until[iid] = time.monotonic() + self._offline_cooldown_seconds
            except Exception as e:
                self._a2s_fail_cooldown_until[iid] = time.monotonic() + self._offline_cooldown_seconds
                logger.debug(f"A2S query error para '{iid}': {e}")

        return []

    async def _query_a2s_players(
        self,
        host: Optional[str] = None,
        query_port: Optional[int] = None,
    ) -> tuple[List[Dict[str, Any]], bool]:
        """Consulta UDP al puerto Steam Query (27015) para A2S_PLAYER fuera del event loop."""
        target_host = host or settings.rcon_host
        target_port = int(query_port or settings.query_port)

        def _sync_a2s() -> tuple[List[Dict[str, Any]], bool]:
            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sock.settimeout(1.5)
                # Packet A2S_PLAYER request challenge
                req = b"\xFF\xFF\xFF\xFF\x55\xFF\xFF\xFF\xFF"
                sock.sendto(req, (target_host, target_port))
                data, _ = sock.recvfrom(1400)
                if len(data) >= 9 and data[4] == 0x41:
                    # Received challenge token
                    challenge = data[5:9]
                    req2 = b"\xFF\xFF\xFF\xFF\x55" + challenge
                    sock.sendto(req2, (target_host, target_port))
                    data2, _ = sock.recvfrom(4096)
                    if len(data2) >= 6 and data2[4] == 0x44:
                        num_players = data2[5]
                        offset = 6
                        results = []
                        for _ in range(num_players):
                            if offset >= len(data2):
                                break
                            # index byte
                            offset += 1
                            # string name null terminated
                            name_end = data2.find(b"\x00", offset)
                            if name_end == -1:
                                break
                            p_name = data2[offset:name_end].decode("utf-8", errors="replace").strip()
                            offset = name_end + 1 + 4 + 4  # skip name, score (int32), duration (float)
                            if p_name and p_name != "0":
                                results.append({
                                    "name": p_name,
                                    "steam_id": "N/A",
                                    "status": "online",
                                    "last_seen": datetime.now().strftime("%d/%m/%Y %H:%M")
                                })
                        return results, True
            except Exception:
                return [], False
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
            return [], False

        try:
            return await asyncio.to_thread(_sync_a2s)
        except Exception:
            return [], False

    def get_all_history(self, instance_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Devuelve el historial completo de todos los jugadores que han ingresado."""
        iid = str(instance_id or self.instance_id or "main")
        db_obj = self._get_db_if_ready()
        if db_obj is not None:
            try:
                loaded = db_obj.load_players(iid)
                normalized = {
                    sid: self._normalize_player(sid, pdata)
                    for sid, pdata in loaded.items()
                    if isinstance(pdata, dict)
                }
                if iid == self.instance_id:
                    self._player_history = normalized
                    self._loaded_db_path = db_obj.db_path
                return list(normalized.values())
            except Exception as e:
                logger.debug(f"Error consultando historial de jugadores en SQLite: {e}")
        return list(self._player_history.values())

    async def kick(self, steam_id: str) -> str:
        """Expulsa a un superviviente mediante RCON."""
        return await process_manager.rcon.kick_player(steam_id)

    async def ban(self, steam_id: str) -> str:
        """Banea a un superviviente mediante RCON y lo marca en el historial."""
        self._sync_from_db_if_needed()
        if steam_id in self._player_history:
            self._player_history[steam_id]["banned"] = True
            self._save_history()
        return await process_manager.rcon.ban_player(steam_id)

    async def message_player(self, steam_id: str, message: str) -> str:
        """Envía un mensaje privado in-game al superviviente vía RCON."""
        safe_msg = message.replace('"', '\"')
        return await process_manager.rcon.send_command(f'ServerChatToPlayer "{steam_id}" {safe_msg}')

    async def unban(self, steam_id: str) -> str:
        """Desbanea a un superviviente."""
        self._sync_from_db_if_needed()
        if steam_id in self._player_history:
            self._player_history[steam_id]["banned"] = False
            self._save_history()
        return await process_manager.rcon.unban_player(steam_id)

player_manager = PlayerManager()
