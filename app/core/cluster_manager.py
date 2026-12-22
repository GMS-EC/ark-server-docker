import os
import re
import json
import asyncio
import logging
from pathlib import Path
from typing import Dict, Any, List, Optional
from datetime import datetime

from app.config import settings
from app.core.instance_context import DEFAULT_INSTANCE_ID
from app.core.instance_registry import (
    instance_registry,
    strip_secrets,
    validate_alt_save_dir,
)
from app.core.rcon_client import ArkRconClient
from app.core.process_manager import process_manager

logger = logging.getLogger("arkserver.cluster")

OFFICIAL_MAPS = [
    {"id": "TheIsland", "name": "The Island", "server_port": 7777, "query_port": 27015, "rcon_port": 27020, "alt_save_dir": "TheIsland"},
    {"id": "ScorchedEarth_P", "name": "Scorched Earth", "server_port": 7779, "query_port": 27016, "rcon_port": 27021, "alt_save_dir": "ScorchedEarth"},
    {"id": "Aberration_P", "name": "Aberration", "server_port": 7781, "query_port": 27017, "rcon_port": 27022, "alt_save_dir": "Aberration"},
    {"id": "Extinction", "name": "Extinction", "server_port": 7783, "query_port": 27018, "rcon_port": 27023, "alt_save_dir": "Extinction"},
    {"id": "Ragnarok", "name": "Ragnarok", "server_port": 7785, "query_port": 27019, "rcon_port": 27024, "alt_save_dir": "Ragnarok"},
    {"id": "Valguero_P", "name": "Valguero", "server_port": 7787, "query_port": 27020, "rcon_port": 27025, "alt_save_dir": "Valguero"},
    {"id": "Genesis", "name": "Genesis: Parte 1", "server_port": 7789, "query_port": 27021, "rcon_port": 27026, "alt_save_dir": "Genesis1"},
    {"id": "Gen2", "name": "Genesis: Parte 2", "server_port": 7791, "query_port": 27022, "rcon_port": 27027, "alt_save_dir": "Genesis2"},
    {"id": "CrystalIsles", "name": "Crystal Isles", "server_port": 7793, "query_port": 27023, "rcon_port": 27028, "alt_save_dir": "CrystalIsles"},
    {"id": "LostIsland", "name": "Lost Island", "server_port": 7795, "query_port": 27024, "rcon_port": 27029, "alt_save_dir": "LostIsland"},
    {"id": "Fjordur", "name": "Fjordur", "server_port": 7797, "query_port": 27025, "rcon_port": 27030, "alt_save_dir": "Fjordur"},
    {"id": "TheCenter", "name": "The Center", "server_port": 7799, "query_port": 27026, "rcon_port": 27031, "alt_save_dir": "TheCenter"}
]


class ClusterManager:
    """
    Gestor centralizado del Clúster y de múltiples instancias de ARK.
    Delega el runtime por instancia (estado, subprocesos, buffers de consola,
    cliente RCON, rutas `/clusters` + `AltSaveDir` y puertos) en `instance_registry`
    y `process_manager`, conservando la persistencia SQLite no-cascada con cifrado `enc1$`.
    """

    def __init__(self):
        self._config_file = settings.ark_data_dir / "ark_cluster_instances.json"
        self._instances: Dict[str, Dict[str, Any]] = {}
        self.connected_websockets: Dict[str, set] = {}
        self._loaded_db_path: Optional[Path] = None
        self._load_instances()

    def _get_db_if_ready(self) -> Optional[Any]:
        try:
            from app.core.database import db
        except Exception:
            return None
        if db._initialized or db.db_path.exists():
            return db
        return None

    def _default_main_instance(self) -> Dict[str, Any]:
        return {
            "id": DEFAULT_INSTANCE_ID,
            "name": "The Island" if settings.world.lower() == "theisland" else settings.world,
            "map": settings.world,
            "session_name": settings.session_name,
            "server_port": settings.server_port,
            "query_port": settings.query_port,
            "rcon_port": settings.rcon_port,
            "rcon_password": settings.admin_ark_password,
            "server_password": settings.server_password,
            "max_players": settings.max_players,
            "alt_save_dir": settings.world,
            "public_address": "",
            "public_game_address": "",
            "is_primary": True,
            "enabled": True,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _sync_instance_to_registry(self, inst_id: str, inst: Dict[str, Any]) -> None:
        """Sincroniza una instancia con `instance_registry` y enlaza el set de WebSockets."""
        rt = instance_registry.register(inst_id, inst)
        self.connected_websockets[inst_id] = rt.connected_websockets

    def _db_row_to_instance(self, row: Dict[str, Any], db_obj: Any) -> Dict[str, Any]:
        iid = str(row["id"])
        cfg = dict(row.get("config") or {}) if isinstance(row.get("config"), dict) else {}
        rcon_raw = str(cfg.get("rcon_password") or "")
        server_raw = str(cfg.get("server_password") or "")

        rcon_plain = db_obj.decrypt_value(rcon_raw) if rcon_raw else (settings.admin_ark_password if iid == DEFAULT_INSTANCE_ID else "")
        server_plain = db_obj.decrypt_value(server_raw) if server_raw else (settings.server_password if iid == DEFAULT_INSTANCE_ID else "")

        map_name = str(row.get("map_name") or cfg.get("map") or settings.world)
        inst = dict(cfg)
        inst.update(
            {
                "id": iid,
                "name": str(row.get("name") or iid),
                "map": map_name,
                "session_name": str(cfg.get("session_name") or settings.session_name),
                "server_port": int(row.get("server_port") or settings.server_port),
                "query_port": int(row.get("query_port") or settings.query_port),
                "rcon_port": int(row.get("rcon_port") or settings.rcon_port),
                "rcon_password": rcon_plain,
                "server_password": server_plain,
                "max_players": int(row.get("max_players") or settings.max_players),
                "alt_save_dir": str(row.get("alt_save_dir") or map_name),
                "public_address": str(cfg.get("public_address") or "").strip(),
                "public_game_address": str(cfg.get("public_game_address") or "").strip(),
                "is_primary": bool(cfg.get("is_primary", iid == DEFAULT_INSTANCE_ID)),
                "enabled": bool(row.get("enabled", True)),
                "created_at": str(row.get("created_at") or ""),
            }
        )
        return inst

    def _upsert_instance_to_db(self, instance_id: str, inst: Dict[str, Any], db_obj: Optional[Any] = None) -> None:
        """Persiste un nodo vía upsert_instance (NUNCA borrar+reinsertar para evitar ON DELETE CASCADE) cifrando secretos con enc1$."""
        if db_obj is None:
            from app.core.database import db as db_obj

        iid = str(instance_id or inst.get("id") or DEFAULT_INSTANCE_ID).strip()
        map_name = str(inst.get("map") or inst.get("map_name") or settings.world)
        alt_save = validate_alt_save_dir(inst.get("alt_save_dir"), fallback=map_name)

        reserved_cols = {
            "id",
            "name",
            "map",
            "map_name",
            "alt_save_dir",
            "server_port",
            "query_port",
            "rcon_port",
            "max_players",
            "enabled",
            "config",
            "config_json",
            "updated_at",
            "status",
            "cluster_id",
            "paths",
        }
        extra_cfg: Dict[str, Any] = {
            k: v for k, v in inst.items() if k not in reserved_cols
        }

        for secret_key in ("rcon_password", "server_password"):
            val = extra_cfg.get(secret_key)
            if isinstance(val, str) and val.strip():
                extra_cfg[secret_key] = db_obj.encrypt_value(val)
            else:
                extra_cfg[secret_key] = ""

        db_obj.upsert_instance(
            instance_id=iid,
            name=str(inst.get("name") or iid),
            map_name=map_name,
            alt_save_dir=alt_save,
            server_port=int(inst.get("server_port") or settings.server_port),
            query_port=int(inst.get("query_port") or settings.query_port),
            rcon_port=int(inst.get("rcon_port") or settings.rcon_port),
            max_players=int(inst.get("max_players") or settings.max_players),
            enabled=bool(inst.get("enabled", True)),
            config=extra_cfg,
        )
        self._loaded_db_path = db_obj.db_path

    def _sync_from_db_if_needed(self) -> None:
        db_obj = self._get_db_if_ready()
        if db_obj is not None and self._loaded_db_path != db_obj.db_path:
            self._load_instances()

    def reload(self) -> None:
        """Recarga el registro de instancias desde SQLite (o fallback JSON si SQLite no está listo)."""
        self._load_instances()

    def _load_instances(self):
        """Carga el registro de instancias desde SQLite (o JSON legado solo lectura) y sincroniza `instance_registry`."""
        db_obj = self._get_db_if_ready()
        loaded_from_db = False

        if db_obj is not None:
            try:
                rows = db_obj.list_instances()
                self._instances = {
                    str(r["id"]): self._db_row_to_instance(r, db_obj)
                    for r in rows
                }
                self._loaded_db_path = db_obj.db_path
                loaded_from_db = True
            except Exception as e:
                logger.error(f"Error cargando instancias desde SQLite: {e}")
                self._instances = {}

        if not loaded_from_db:
            if self._config_file.exists():
                try:
                    with open(self._config_file, "r", encoding="utf-8") as f:
                        raw = json.load(f)
                    self._instances = raw if isinstance(raw, dict) else {}
                except Exception as e:
                    logger.error(f"Error cargando ark_cluster_instances.json: {e}")
                    self._instances = {}
            else:
                self._instances = {}

        if DEFAULT_INSTANCE_ID in self._instances:
            curr_name = self._instances[DEFAULT_INSTANCE_ID].get("name", "")
            if curr_name.startswith("Servidor") or curr_name.startswith("Principal ("):
                map_val = self._instances[DEFAULT_INSTANCE_ID].get("map", settings.world)
                map_title = "The Island" if map_val.lower() == "theisland" else map_val
                self._instances[DEFAULT_INSTANCE_ID]["name"] = map_title
                if loaded_from_db:
                    self._upsert_instance_to_db(DEFAULT_INSTANCE_ID, self._instances[DEFAULT_INSTANCE_ID], db_obj=db_obj)

        # Sincronizar todos los nodos con instance_registry (puede iniciar vacío si el usuario aún no ha creado mapas)
        for inst_id, inst in list(self._instances.items()):
            try:
                self._sync_instance_to_registry(inst_id, inst)
            except ValueError as e:
                logger.warning(f"Instancia '{inst_id}' omitida del registro por configuración inválida: {e}")

    def _save_instances(self):
        """Persiste todas las instancias actuales en SQLite vía upsert (sin tocar archivos JSON legados)."""
        try:
            from app.core.database import db
            for inst_id, inst in list(self._instances.items()):
                if isinstance(inst, dict):
                    self._upsert_instance_to_db(inst_id, inst, db_obj=db)
                    self._sync_instance_to_registry(inst_id, inst)
        except Exception as e:
            logger.error(f"Error guardando instancias en SQLite: {e}")

    def get_official_maps(self) -> List[Dict[str, Any]]:
        return OFFICIAL_MAPS

    def suggest_next_ports(self) -> Dict[str, int]:
        """Calcula los siguientes puertos libres para una nueva instancia."""
        self._sync_from_db_if_needed()
        used_server = {inst.get("server_port", 7777) for inst in self._instances.values()}
        used_query = {inst.get("query_port", 27015) for inst in self._instances.values()}
        used_rcon = {inst.get("rcon_port", 27020) for inst in self._instances.values()}

        next_server = 7777
        while next_server in used_server:
            next_server += 2

        next_query = 27015
        while next_query in used_query:
            next_query += 1

        next_rcon = 27020
        while next_rcon in used_rcon:
            next_rcon += 1

        return {
            "server_port": next_server,
            "query_port": next_query,
            "rcon_port": next_rcon
        }

    def get_instance_paths(self, instance_id: str) -> Dict[str, Path]:
        self._sync_from_db_if_needed()
        return instance_registry.resolve_paths(instance_id)

    def get_instance_ports(self, instance_id: str) -> Dict[str, int]:
        self._sync_from_db_if_needed()
        return instance_registry.resolve_ports(instance_id)

    def _public_instance_view(self, inst_id: str, inst: Dict[str, Any]) -> Dict[str, Any]:
        """Devuelve representación pública segura (sin contraseñas) enriquecida con estado y rutas."""
        item = strip_secrets(inst)
        item["status"] = self.get_instance_status(inst_id)
        item["cluster_id"] = settings.cluster_id
        try:
            paths = instance_registry.resolve_paths(inst_id)
            item["paths"] = {k: str(v) for k, v in paths.items()}
        except Exception:
            pass
        return item

    def list_instances(self) -> List[Dict[str, Any]]:
        """Devuelve la lista de instancias con su estado en vivo (sin secretos)."""
        self._sync_from_db_if_needed()
        return [
            self._public_instance_view(inst_id, inst)
            for inst_id, inst in self._instances.items()
        ]

    def get_instance(self, instance_id: str) -> Optional[Dict[str, Any]]:
        self._sync_from_db_if_needed()
        inst = self._instances.get(instance_id)
        if not inst:
            return None
        return self._public_instance_view(instance_id, inst)

    def get_instance_status(self, instance_id: str) -> str:
        self._sync_from_db_if_needed()
        if instance_id != DEFAULT_INSTANCE_ID and not instance_registry.has(instance_id):
            return "OFFLINE"
        return process_manager.get_status(instance_id=instance_id)

    def get_instance_pid(self, instance_id: str) -> Optional[int]:
        self._sync_from_db_if_needed()
        if instance_id != DEFAULT_INSTANCE_ID and not instance_registry.has(instance_id):
            return None
        return process_manager.get_server_pid(instance_id=instance_id)

    def get_rcon_client(self, instance_id: str) -> ArkRconClient:
        self._sync_from_db_if_needed()
        return instance_registry.get(instance_id, fallback_to_main=True).rcon

    def get_log_buffer(self, instance_id: str) -> List[str]:
        self._sync_from_db_if_needed()
        return process_manager.get_log_buffer(instance_id=instance_id)

    async def broadcast_log(self, instance_id: str, message: str):
        self._sync_from_db_if_needed()
        await process_manager.broadcast_log(message, instance_id=instance_id)

    async def send_command(self, instance_id: str, command: str) -> str:
        self._sync_from_db_if_needed()
        return await process_manager.send_command(command, instance_id=instance_id)

    def _write_arkmanager_instance_cfg(self, instance_id: str) -> None:
        """Genera el archivo de configuración de instancia para arkmanager (/etc/arkmanager/instances/<id>.cfg)."""
        if instance_id == DEFAULT_INSTANCE_ID:
            return

        inst = self._instances.get(instance_id)
        if not inst:
            return

        rt = instance_registry.get(instance_id, fallback_to_main=False)
        paths = rt.get_paths()
        cluster_id = settings.cluster_id
        cluster_dir = str(paths["cluster_dir"])

        cfg_content = (
            f"# Configuración de Instancia Clúster: {rt.name}\n"
            f"serverMap=\"{rt.map_name}\"\n"
            f"ark_SessionName=\"{rt.session_name}\"\n"
            f"ark_ServerPassword=\"{rt.get_server_password()}\"\n"
            f"ark_ServerAdminPassword=\"{rt.get_rcon_password()}\"\n"
            f"rconpassword=\"{rt.get_rcon_password()}\"\n"
            f"ark_RCONEnabled=\"True\"\n"
            f"ark_RCONPort=\"{rt.rcon_port}\"\n"
            f"rconport=\"{rt.rcon_port}\"\n"
            f"ark_Port=\"{rt.server_port}\"\n"
            f"ark_QueryPort=\"{rt.query_port}\"\n"
            f"ark_MaxPlayers=\"{rt.max_players}\"\n"
            f"ark_AltSaveDirectoryName=\"{rt.alt_save_dir}\"\n"
            f"arkopt_clusterid=\"{cluster_id}\"\n"
            f"arkopt_ClusterDirOverride=\"{cluster_dir}\"\n"
            f"arkNoPortDecrement=\"true\"\n"
        )

        instances_dir = Path("/etc/arkmanager/instances")
        try:
            if instances_dir.exists() or os.access("/etc/arkmanager", os.W_OK):
                instances_dir.mkdir(parents=True, exist_ok=True)
                cfg_path = instances_dir / f"{instance_id}.cfg"
                with open(cfg_path, "w", encoding="utf-8", newline="\n") as f:
                    f.write(cfg_content)
        except Exception as e:
            logger.debug(f"No se pudo escribir /etc/arkmanager/instances/{instance_id}.cfg: {e}")

    def create_instance(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """Crea un nuevo servidor / mapa dentro del clúster."""
        self._sync_from_db_if_needed()
        raw_name = data.get("name", "").strip() or "Nuevo Mapa"
        map_id = data.get("map", "ScorchedEarth_P").strip()

        slug = re.sub(r'[^a-zA-Z0-9]', '', raw_name.lower()) or "map"
        inst_id = slug
        count = 1
        while inst_id in self._instances:
            count += 1
            inst_id = f"{slug}_{count}"

        ports = self.suggest_next_ports()
        server_port = int(data.get("server_port") or ports["server_port"])
        query_port = int(data.get("query_port") or ports["query_port"])
        rcon_port = int(data.get("rcon_port") or ports["rcon_port"])

        for existing in self._instances.values():
            if existing.get("server_port") == server_port:
                return {"success": False, "error": f"El puerto de juego {server_port} ya está en uso por {existing.get('name')}"}
            if existing.get("query_port") == query_port:
                return {"success": False, "error": f"El puerto query {query_port} ya está en uso por {existing.get('name')}"}
            if existing.get("rcon_port") == rcon_port:
                return {"success": False, "error": f"El puerto RCON {rcon_port} ya está en uso por {existing.get('name')}"}

        raw_alt_save = data.get("alt_save_dir", "")
        try:
            alt_save_dir = validate_alt_save_dir(raw_alt_save, fallback=map_id)
        except ValueError as exc:
            return {"success": False, "error": str(exc)}

        instance_info = {
            "id": inst_id,
            "name": raw_name,
            "map": map_id,
            "session_name": data.get("session_name", f"{settings.session_name} - {raw_name}"),
            "server_port": server_port,
            "query_port": query_port,
            "rcon_port": rcon_port,
            "rcon_password": data.get("rcon_password", settings.admin_ark_password),
            "server_password": data.get("server_password", settings.server_password),
            "max_players": int(data.get("max_players") or settings.max_players),
            "alt_save_dir": alt_save_dir,
            "public_address": str(data.get("public_address") or "").strip(),
            "public_game_address": str(data.get("public_game_address") or "").strip(),
            "is_primary": False,
            "enabled": True,
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        }

        self._instances[inst_id] = instance_info
        self._sync_instance_to_registry(inst_id, instance_info)
        self._upsert_instance_to_db(inst_id, instance_info)

        instance_registry.get(inst_id).append_log(
            f"[ARK Server Manager] Instancia {raw_name} agregada al clúster."
        )

        self._write_arkmanager_instance_cfg(inst_id)
        logger.info(f"Instancia de clúster creada: {inst_id} ({map_id})")
        return {"success": True, "instance": self._public_instance_view(inst_id, instance_info)}

    def update_instance(self, instance_id: str, data: Dict[str, Any]) -> Dict[str, Any]:
        """Actualiza parámetros de una instancia existente (siempre vía upsert, sin borrar la fila)."""
        self._sync_from_db_if_needed()
        if instance_id not in self._instances:
            return {"success": False, "error": "Instancia no encontrada"}

        inst = self._instances[instance_id]
        if "alt_save_dir" in data and data["alt_save_dir"] is not None:
            try:
                inst["alt_save_dir"] = validate_alt_save_dir(data["alt_save_dir"], fallback=inst.get("map"))
            except ValueError as exc:
                return {"success": False, "error": str(exc)}

        if "name" in data:
            inst["name"] = data["name"].strip()
        if "session_name" in data:
            inst["session_name"] = data["session_name"].strip()
        if "server_password" in data:
            inst["server_password"] = data["server_password"].strip()
        if "rcon_password" in data:
            inst["rcon_password"] = data["rcon_password"].strip()
        if "max_players" in data:
            inst["max_players"] = int(data["max_players"])
        if "enabled" in data:
            inst["enabled"] = bool(data["enabled"])
        if "public_address" in data and data["public_address"] is not None:
            inst["public_address"] = str(data["public_address"]).strip()
        if "public_game_address" in data and data["public_game_address"] is not None:
            inst["public_game_address"] = str(data["public_game_address"]).strip()

        if self.get_instance_status(instance_id) == "RUNNING":
            if any(k in data for k in ("server_port", "query_port", "rcon_port")):
                return {"success": False, "error": "Detén la instancia antes de cambiar sus puertos"}
        else:
            if "server_port" in data:
                inst["server_port"] = int(data["server_port"])
            if "query_port" in data:
                inst["query_port"] = int(data["query_port"])
            if "rcon_port" in data:
                inst["rcon_port"] = int(data["rcon_port"])

        self._sync_instance_to_registry(instance_id, inst)
        self._upsert_instance_to_db(instance_id, inst)
        self._write_arkmanager_instance_cfg(instance_id)
        return {"success": True, "instance": self._public_instance_view(instance_id, inst)}

    def delete_instance(self, instance_id: str) -> Dict[str, Any]:
        """Elimina una instancia del clúster (incluida la primaria si el usuario desea partir desde cero)."""
        self._sync_from_db_if_needed()
        if instance_id not in self._instances:
            return {"success": False, "error": "Instancia no encontrada"}

        if self.get_instance_status(instance_id) == "RUNNING":
            return {"success": False, "error": "Detén la instancia antes de eliminarla"}

        del self._instances[instance_id]
        self.connected_websockets.pop(instance_id, None)
        try:
            instance_registry.unregister(instance_id)
        except ValueError:
            pass

        try:
            from app.core.database import db
            db.delete_instance(instance_id)
        except Exception as e:
            logger.error(f"Error eliminando instancia {instance_id} en SQLite: {e}")

        cfg_path = Path(f"/etc/arkmanager/instances/{instance_id}.cfg")
        if cfg_path.exists():
            try:
                cfg_path.unlink()
            except Exception:
                pass

        return {"success": True}

    async def start_instance(self, instance_id: str) -> bool:
        """Inicia una instancia específica del clúster delegando en `instance_registry` y `process_manager`."""
        self._sync_from_db_if_needed()
        if instance_id == DEFAULT_INSTANCE_ID:
            return await process_manager.start_server(instance_id=DEFAULT_INSTANCE_ID)

        inst = self._instances.get(instance_id)
        if not inst:
            return False

        self._sync_instance_to_registry(instance_id, inst)
        self._write_arkmanager_instance_cfg(instance_id)

        paths = instance_registry.resolve_paths(instance_id)
        try:
            paths["cluster_target_dir"].mkdir(parents=True, exist_ok=True)
        except Exception:
            pass

        return await process_manager.start_server(instance_id=instance_id)

    async def stop_instance(self, instance_id: str) -> bool:
        """Detiene una instancia específica del clúster con guardado de mundo previo."""
        self._sync_from_db_if_needed()
        if instance_id != DEFAULT_INSTANCE_ID and instance_id not in self._instances:
            return False
        return await process_manager.stop_server(instance_id=instance_id)

    async def restart_instance(self, instance_id: str) -> bool:
        self._sync_from_db_if_needed()
        if instance_id != DEFAULT_INSTANCE_ID and instance_id not in self._instances:
            return False
        return await process_manager.restart_server(instance_id=instance_id)

    async def start_all(self) -> Dict[str, Any]:
        """Arranca todos los nodos del clúster de forma escalonada."""
        self._sync_from_db_if_needed()
        results = {}
        for inst_id, inst in list(self._instances.items()):
            if inst.get("enabled", True):
                ok = await self.start_instance(inst_id)
                results[inst_id] = ok
                await asyncio.sleep(3)
        return {"success": True, "results": results}

    async def stop_all(self) -> Dict[str, Any]:
        """Detiene todos los nodos del clúster de forma segura."""
        self._sync_from_db_if_needed()
        results = {}
        for inst_id in list(self._instances.keys()):
            ok = await self.stop_instance(inst_id)
            results[inst_id] = ok
        return {"success": True, "results": results}

    def list_cluster_tributes(self) -> List[Dict[str, Any]]:
        """
        Explora la carpeta compartida del clúster (/home/steam/clusters/<ClusterID> o /clusters).
        Detecta supervivientes, dinosaurios e inventarios subidos a los obeliscos.
        """
        cluster_root = settings.cluster_dir
        target_dir = cluster_root / settings.cluster_id if (cluster_root / settings.cluster_id).exists() else cluster_root

        tributes = []
        if not target_dir.exists():
            return tributes

        try:
            for item in target_dir.iterdir():
                if item.is_file():
                    fname = item.name
                    size_kb = round(item.stat().st_size / 1024, 2)
                    mtime = datetime.fromtimestamp(item.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")

                    steam_id = ""
                    data_type = "Tributo / Objeto"
                    if fname.endswith(".arkprofile"):
                        data_type = "Superviviente (Perfil)"
                        steam_id = fname.replace(".arkprofile", "")
                    elif ".arkpdino" in fname:
                        data_type = "Criatura (Dino)"
                        parts = fname.split("_")
                        if len(parts) > 1 and parts[0].isdigit():
                            steam_id = parts[0]
                    elif fname.isdigit() and len(fname) == 17:
                        data_type = "Inventario de Obelisco"
                        steam_id = fname

                    tributes.append({
                        "filename": fname,
                        "steam_id": steam_id,
                        "data_type": data_type,
                        "size_kb": size_kb,
                        "updated_at": mtime
                    })
        except Exception as e:
            logger.error(f"Error listando tributos de clúster: {e}")

        return sorted(tributes, key=lambda x: x["updated_at"], reverse=True)

    def delete_cluster_tribute(self, filename: str) -> bool:
        """Elimina un archivo corrupto o atascado de la nube de transferencia del clúster."""
        cluster_root = settings.cluster_dir
        target_dir = cluster_root / settings.cluster_id if (cluster_root / settings.cluster_id).exists() else cluster_root
        target_file = target_dir / filename

        try:
            resolved = target_file.resolve()
            if cluster_root.resolve() not in resolved.parents:
                return False
            if resolved.exists() and resolved.is_file():
                resolved.unlink()
                return True
        except Exception:
            pass
        return False

    def sync_rates_to_all(self, rates: Dict[str, Any]) -> Dict[str, Any]:
        """Sincroniza multiplicadores a todos los archivos .ini de las instancias del clúster."""
        self._sync_from_db_if_needed()
        from app.core.ark_settings_manager import ark_settings_manager
        ok_main = ark_settings_manager.save_settings({"multipliers": rates})

        count = 1 if ok_main else 0
        for inst_id in list(self._instances.keys()):
            if inst_id == DEFAULT_INSTANCE_ID:
                continue
            try:
                alt_config_dir = instance_registry.resolve_paths(inst_id)["config_dir"]
            except Exception:
                continue
            alt_config_dir.mkdir(parents=True, exist_ok=True)
            if alt_config_dir.exists():
                gus = alt_config_dir / "GameUserSettings.ini"
                game = alt_config_dir / "Game.ini"
                if gus.exists():
                    gus_updates = {}
                    if "xp" in rates: gus_updates["XPMultiplier"] = str(rates["xp"])
                    if "taming" in rates: gus_updates["TamingSpeedMultiplier"] = str(rates["taming"])
                    if "harvest" in rates: gus_updates["HarvestAmountMultiplier"] = str(rates["harvest"])
                    ark_settings_manager.update_ini_section(gus, "ServerSettings", gus_updates)
                if game.exists():
                    game_updates = {}
                    if "mating" in rates: game_updates["MatingIntervalMultiplier"] = str(rates["mating"])
                    if "hatch" in rates: game_updates["EggHatchSpeedMultiplier"] = str(rates["hatch"])
                    if "mature" in rates: game_updates["BabyMatureSpeedMultiplier"] = str(rates["mature"])
                    ark_settings_manager.update_ini_section(game, "/script/shootergame.shootergamemode", game_updates)
                count += 1

        return {"success": True, "synced_nodes": count}


cluster_manager = ClusterManager()
