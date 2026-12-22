"""Registro unificado y thread-safe de runtimes por instancia de servidor ARK.

Cada instancia registrada dispone de un slot aislado (`InstanceRuntime`) con:
- Estado de ciclo de vida y referencia al subproceso/tareas asíncronas.
- Buffer de consola acotado (`deque`) y conjunto de WebSockets conectados.
- Cliente RCON propio (`ArkRconClient`) con sus credenciales y puerto.
- Resolución segura de rutas (compartiendo `/clusters` y aislando `AltSaveDir`) y puertos.

No realiza importaciones de `process_manager`, `cluster_manager` ni `database` en
nivel de módulo para evitar dependencias circulares y no toca el disco al importar.
"""

import asyncio
import re
import threading
from collections import deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Set

from app.config import settings
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    get_current_instance_id,
    sanitize_instance_id,
    validate_instance_id,
)
from app.core.rcon_client import ArkRconClient

ALT_SAVE_DIR_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{1,64}$")
DEFAULT_LOG_BUFFER_MAXLEN = 1000
_SECRET_KEY_PARTS = ("password", "secret", "token", "webhook", "api_key")


def validate_alt_save_dir(alt_save_dir: Any, fallback: Optional[str] = None) -> str:
    """Valida `AltSaveDir` contra path traversal y rutas absolutas.

    Lanza ``ValueError`` si el valor intenta escapar del directorio ``Saved/``.
    """
    if alt_save_dir is None or (isinstance(alt_save_dir, str) and not alt_save_dir.strip()):
        if fallback is not None:
            alt_save_dir = fallback
        else:
            raise ValueError("alt_save_dir no puede estar vacío.")

    if not isinstance(alt_save_dir, str):
        raise ValueError(f"alt_save_dir inválido (se esperaba str): {alt_save_dir!r}")

    cleaned = alt_save_dir.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or ".." in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ":" in cleaned
        or not ALT_SAVE_DIR_PATTERN.fullmatch(cleaned)
    ):
        raise ValueError(
            f"alt_save_dir inválido o inseguro: {alt_save_dir!r}. "
            "Debe coincidir con ^[a-zA-Z0-9._-]{1,64}$ sin separadores ni '..'."
        )

    saved_root = (settings.ark_data_dir / "ShooterGame" / "Saved").resolve()
    candidate = (saved_root / cleaned).resolve()
    try:
        candidate.relative_to(saved_root)
    except ValueError as exc:
        raise ValueError(f"alt_save_dir fuera del directorio permitido: {alt_save_dir!r}") from exc

    return cleaned


def strip_secrets(data: Dict[str, Any]) -> Dict[str, Any]:
    """Devuelve una copia superficial del diccionario sin claves sensibles."""
    clean: Dict[str, Any] = {}
    for key, value in data.items():
        key_lower = str(key).lower()
        if any(part in key_lower for part in _SECRET_KEY_PARTS):
            continue
        clean[key] = value
    return clean


class InstanceRuntime:
    """Contenedor aislado de estado, consola, RCON, rutas y puertos para una instancia ARK."""

    def __init__(
        self,
        instance_id: str,
        *,
        name: Optional[str] = None,
        map_name: Optional[str] = None,
        session_name: Optional[str] = None,
        alt_save_dir: Optional[str] = None,
        server_port: Optional[int] = None,
        query_port: Optional[int] = None,
        rcon_port: Optional[int] = None,
        rcon_host: Optional[str] = None,
        rcon_password: Optional[str] = None,
        server_password: Optional[str] = None,
        max_players: Optional[int] = None,
        enabled: bool = True,
        is_primary: Optional[bool] = None,
        max_log_lines: int = DEFAULT_LOG_BUFFER_MAXLEN,
    ) -> None:
        self.instance_id: str = validate_instance_id(instance_id)
        self.is_primary: bool = (
            bool(is_primary) if is_primary is not None else (self.instance_id == DEFAULT_INSTANCE_ID)
        )
        self.map_name: str = str(map_name or settings.world)
        self.name: str = str(name or self.instance_id)
        self.session_name: str = str(session_name or settings.session_name)
        self.alt_save_dir: str = validate_alt_save_dir(alt_save_dir, fallback=self.map_name)

        self.server_port: int = int(server_port if server_port is not None else settings.server_port)
        self.query_port: int = int(query_port if query_port is not None else settings.query_port)
        self.rcon_port: int = int(rcon_port if rcon_port is not None else settings.rcon_port)
        self.rcon_host: str = str(rcon_host or settings.rcon_host)
        self.max_players: int = int(max_players if max_players is not None else settings.max_players)
        self.enabled: bool = bool(enabled)

        self._rcon_password: str = (
            str(rcon_password) if rcon_password is not None else settings.admin_ark_password
        )
        self._server_password: str = (
            str(server_password) if server_password is not None else settings.server_password
        )

        # Estado de ciclo de vida y referencias de proceso/tareas
        self.status: str = "OFFLINE"
        self.process: Optional[asyncio.subprocess.Process] = None
        self.reader_task: Optional[asyncio.Task] = None
        self.log_file_task: Optional[asyncio.Task] = None
        self.readiness_task: Optional[asyncio.Task] = None
        self.started_at: Optional[float] = None
        self.intentional_stop: bool = False
        self.server_up_detected: bool = False
        self.is_simulation: bool = False

        # Buffer de consola aislado y WebSockets
        self.log_buffer: Deque[str] = deque(maxlen=max(50, int(max_log_lines)))
        self.connected_websockets: Set[Any] = set()

        # Cliente RCON propio de esta instancia
        self.rcon: ArkRconClient = ArkRconClient(
            host=self.rcon_host,
            port=self.rcon_port,
            password=self._rcon_password,
        )

    def update_config(self, config: Dict[str, Any]) -> None:
        """Actualiza metadatos, puertos, rutas y credenciales RCON del runtime."""
        if "name" in config and config["name"] is not None:
            self.name = str(config["name"]).strip() or self.name
        if "map" in config and config["map"] is not None:
            self.map_name = str(config["map"]).strip() or self.map_name
        elif "map_name" in config and config["map_name"] is not None:
            self.map_name = str(config["map_name"]).strip() or self.map_name
        if "session_name" in config and config["session_name"] is not None:
            self.session_name = str(config["session_name"]).strip() or self.session_name
        if "alt_save_dir" in config and config["alt_save_dir"] is not None:
            self.alt_save_dir = validate_alt_save_dir(config["alt_save_dir"], fallback=self.map_name)
        if "server_port" in config and config["server_port"] is not None:
            self.server_port = int(config["server_port"])
        if "query_port" in config and config["query_port"] is not None:
            self.query_port = int(config["query_port"])
        if "max_players" in config and config["max_players"] is not None:
            self.max_players = int(config["max_players"])
        if "enabled" in config and config["enabled"] is not None:
            self.enabled = bool(config["enabled"])
        if "is_primary" in config and config["is_primary"] is not None:
            self.is_primary = bool(config["is_primary"])
        if "server_password" in config and config["server_password"] is not None:
            self._server_password = str(config["server_password"])

        rcon_changed = False
        if "rcon_port" in config and config["rcon_port"] is not None:
            new_rcon_port = int(config["rcon_port"])
            if new_rcon_port != self.rcon_port:
                self.rcon_port = new_rcon_port
                rcon_changed = True
        if "rcon_host" in config and config["rcon_host"] is not None:
            new_rcon_host = str(config["rcon_host"]).strip() or settings.rcon_host
            if new_rcon_host != self.rcon_host:
                self.rcon_host = new_rcon_host
                rcon_changed = True
        if "rcon_password" in config and config["rcon_password"] is not None:
            new_rcon_pass = str(config["rcon_password"])
            if new_rcon_pass != self._rcon_password:
                self._rcon_password = new_rcon_pass
                rcon_changed = True

        if rcon_changed:
            self.rcon = ArkRconClient(
                host=self.rcon_host,
                port=self.rcon_port,
                password=self._rcon_password,
            )

    def get_rcon_password(self) -> str:
        """Acceso interno a la contraseña RCON (no exponer en API/snapshots)."""
        return self._rcon_password

    def get_server_password(self) -> str:
        """Acceso interno a la contraseña del servidor (no exponer en API/snapshots)."""
        return self._server_password

    def append_log(self, line: str) -> None:
        clean_line = str(line).rstrip("\r\n")
        if clean_line:
            self.log_buffer.append(clean_line)

    def get_logs(self) -> List[str]:
        return list(self.log_buffer)

    def get_ports(self) -> Dict[str, int]:
        return {
            "server_port": self.server_port,
            "query_port": self.query_port,
            "rcon_port": self.rcon_port,
        }

    def get_paths(self) -> Dict[str, Path]:
        """Resuelve rutas de la instancia conservando `/clusters` compartido y aislando `AltSaveDir`."""
        ark_data_dir = settings.ark_data_dir
        cluster_dir = settings.cluster_dir
        cluster_target_dir = cluster_dir / settings.cluster_id
        saved_root = (ark_data_dir / "ShooterGame" / "Saved").resolve()
        safe_alt_save = validate_alt_save_dir(self.alt_save_dir, fallback=self.map_name)
        save_dir = (saved_root / safe_alt_save).resolve()
        # Doble guarda anti-traversal
        save_dir.relative_to(saved_root)

        if self.instance_id == DEFAULT_INSTANCE_ID:
            config_dir = saved_root / "Config" / "LinuxServer"
            log_file = settings.log_file
        else:
            config_dir = save_dir / "Config" / "LinuxServer"
            log_file = save_dir / "Logs" / "ShooterGame.log"

        return {
            "ark_data_dir": ark_data_dir,
            "cluster_dir": cluster_dir,
            "cluster_target_dir": cluster_target_dir,
            "saved_root": saved_root,
            "save_dir": save_dir,
            "config_dir": config_dir,
            "log_file": log_file,
            "ark_server_bin": ark_data_dir / "ShooterGame" / "Binaries" / "Linux" / "ShooterGameServer",
        }

    def to_snapshot(self) -> Dict[str, Any]:
        """Snapshot seguro del estado de la instancia (sin secretos ni contraseñas)."""
        paths = self.get_paths()
        pid = self.process.pid if (self.process and self.process.returncode is None) else None
        return {
            "id": self.instance_id,
            "name": self.name,
            "map": self.map_name,
            "session_name": self.session_name,
            "alt_save_dir": self.alt_save_dir,
            "server_port": self.server_port,
            "query_port": self.query_port,
            "rcon_port": self.rcon_port,
            "max_players": self.max_players,
            "enabled": self.enabled,
            "is_primary": self.is_primary,
            "status": self.status,
            "pid": pid,
            "started_at": self.started_at,
            "log_lines": len(self.log_buffer),
            "cluster_id": settings.cluster_id,
            "paths": {k: str(v) for k, v in paths.items()},
        }


class InstanceRegistry:
    """Registro thread-safe indexado por ``instance_id`` para todos los nodos ARK."""

    def __init__(self, max_log_lines: int = DEFAULT_LOG_BUFFER_MAXLEN) -> None:
        self._lock = threading.RLock()
        self._runtimes: Dict[str, InstanceRuntime] = {}
        self._max_log_lines: int = max(50, int(max_log_lines))

    def _build_default_main_runtime(self) -> InstanceRuntime:
        map_title = "The Island" if settings.world.lower() == "theisland" else settings.world
        return InstanceRuntime(
            instance_id=DEFAULT_INSTANCE_ID,
            name=f"Principal ({map_title})",
            map_name=settings.world,
            session_name=settings.session_name,
            alt_save_dir=settings.world,
            server_port=settings.server_port,
            query_port=settings.query_port,
            rcon_port=settings.rcon_port,
            rcon_host=settings.rcon_host,
            rcon_password=settings.admin_ark_password,
            server_password=settings.server_password,
            max_players=settings.max_players,
            enabled=True,
            is_primary=True,
            max_log_lines=self._max_log_lines,
        )

    def register(
        self,
        instance_id: str,
        config: Optional[Dict[str, Any]] = None,
    ) -> InstanceRuntime:
        """Registra o actualiza de forma thread-safe el runtime de ``instance_id``."""
        iid = validate_instance_id(instance_id)
        cfg = dict(config or {})

        with self._lock:
            existing = self._runtimes.get(iid)
            if existing is not None:
                existing.update_config(cfg)
                return existing

            if iid == DEFAULT_INSTANCE_ID:
                rt = self._build_default_main_runtime()
                if cfg:
                    rt.update_config(cfg)
            else:
                map_name = str(cfg.get("map") or cfg.get("map_name") or settings.world)
                rt = InstanceRuntime(
                    instance_id=iid,
                    name=cfg.get("name") or iid,
                    map_name=map_name,
                    session_name=cfg.get("session_name") or f"{settings.session_name} - {cfg.get('name') or iid}",
                    alt_save_dir=cfg.get("alt_save_dir") or map_name,
                    server_port=cfg.get("server_port", settings.server_port),
                    query_port=cfg.get("query_port", settings.query_port),
                    rcon_port=cfg.get("rcon_port", settings.rcon_port),
                    rcon_host=cfg.get("rcon_host", settings.rcon_host),
                    rcon_password=cfg.get("rcon_password", settings.admin_ark_password),
                    server_password=cfg.get("server_password", settings.server_password),
                    max_players=cfg.get("max_players", settings.max_players),
                    enabled=bool(cfg.get("enabled", True)),
                    is_primary=bool(cfg.get("is_primary", False)),
                    max_log_lines=self._max_log_lines,
                )

            self._runtimes[iid] = rt
            return rt

    def get_or_none(self, instance_id: str) -> Optional[InstanceRuntime]:
        iid = validate_instance_id(instance_id)
        with self._lock:
            return self._runtimes.get(iid)

    def resolve_instance_id(
        self,
        instance_id: Optional[str] = None,
        *,
        default: str = DEFAULT_INSTANCE_ID,
    ) -> str:
        """Resuelve y sanea el ``instance_id`` activo o explícito usando ``ContextVar`` como fallback."""
        safe_default = sanitize_instance_id(default, default=DEFAULT_INSTANCE_ID)
        if instance_id is not None:
            return sanitize_instance_id(str(instance_id), default=safe_default)
        ctx_iid = get_current_instance_id()
        return sanitize_instance_id(ctx_iid or safe_default, default=DEFAULT_INSTANCE_ID)

    def resolve_runtime(
        self,
        instance_id: Optional[str] = None,
        *,
        default: str = DEFAULT_INSTANCE_ID,
    ) -> Optional[InstanceRuntime]:
        """Resuelve el runtime de la instancia sin caer en 'main' para nodos secundarios."""
        iid = self.resolve_instance_id(instance_id, default=default)
        rt = self.get_or_none(iid)
        if rt is not None:
            return rt
        if iid == DEFAULT_INSTANCE_ID:
            return self.get(DEFAULT_INSTANCE_ID)
        return None

    def get(
        self,
        instance_id: Optional[str] = None,
        *,
        fallback_to_main: bool = False,
    ) -> InstanceRuntime:
        """Obtiene el runtime para ``instance_id`` (o el del ``ContextVar`` activo)."""
        target = get_current_instance_id() if instance_id is None else instance_id
        iid = validate_instance_id(target)

        with self._lock:
            rt = self._runtimes.get(iid)
            if rt is not None:
                return rt
            if iid == DEFAULT_INSTANCE_ID:
                rt = self._build_default_main_runtime()
                self._runtimes[DEFAULT_INSTANCE_ID] = rt
                return rt
            if fallback_to_main:
                return self.get(DEFAULT_INSTANCE_ID)
            raise KeyError(f"Instancia no registrada en InstanceRegistry: {iid}")

    def get_current(self) -> InstanceRuntime:
        """Obtiene el runtime correspondiente al ``ContextVar`` activo (fallback a ``main``)."""
        return self.get(get_current_instance_id(), fallback_to_main=True)

    def has(self, instance_id: str) -> bool:
        try:
            iid = validate_instance_id(instance_id)
        except ValueError:
            return False
        with self._lock:
            return iid in self._runtimes

    def unregister(self, instance_id: str) -> Optional[InstanceRuntime]:
        """Elimina del registro una instancia secundaria."""
        iid = validate_instance_id(instance_id)
        if iid == DEFAULT_INSTANCE_ID:
            raise ValueError("No se puede desregistrar la instancia principal 'main'.")
        with self._lock:
            return self._runtimes.pop(iid, None)

    def list_ids(self) -> List[str]:
        with self._lock:
            if DEFAULT_INSTANCE_ID not in self._runtimes:
                self._runtimes[DEFAULT_INSTANCE_ID] = self._build_default_main_runtime()
            return list(self._runtimes.keys())

    def list_runtimes(self) -> List[Dict[str, Any]]:
        """Devuelve snapshots seguros (sin contraseñas) de todas las instancias registradas."""
        with self._lock:
            if DEFAULT_INSTANCE_ID not in self._runtimes:
                self._runtimes[DEFAULT_INSTANCE_ID] = self._build_default_main_runtime()
            return [rt.to_snapshot() for rt in self._runtimes.values()]

    def get_snapshot(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        """Devuelve el snapshot seguro (sin contraseñas) de una instancia."""
        rt = self.get(instance_id, fallback_to_main=(instance_id is None))
        return rt.to_snapshot()

    def resolve_paths(self, instance_id: Optional[str] = None) -> Dict[str, Path]:
        rt = self.get(instance_id, fallback_to_main=(instance_id is None))
        return rt.get_paths()

    def resolve_ports(self, instance_id: Optional[str] = None) -> Dict[str, int]:
        rt = self.get(instance_id, fallback_to_main=(instance_id is None))
        return rt.get_ports()

    def reset(self) -> None:
        """Limpia el registro en memoria (útil para reinicializaciones/pruebas)."""
        with self._lock:
            self._runtimes.clear()


instance_registry = InstanceRegistry()


def resolve_instance_id(
    instance_id: Optional[str] = None,
    *,
    default: str = DEFAULT_INSTANCE_ID,
) -> str:
    """Helper de módulo para resolver/sanear el ``instance_id`` vía ``instance_registry``."""
    return instance_registry.resolve_instance_id(instance_id, default=default)


def resolve_runtime(
    instance_id: Optional[str] = None,
    *,
    default: str = DEFAULT_INSTANCE_ID,
) -> Optional[InstanceRuntime]:
    """Helper de módulo para resolver ``InstanceRuntime`` vía ``instance_registry``."""
    return instance_registry.resolve_runtime(instance_id, default=default)
