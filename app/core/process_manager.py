import os
import sys
import time
import shutil
import asyncio
import logging
import socket
import threading
import psutil
from pathlib import Path
from typing import Set, List, Deque, Dict, Any, Optional
from fastapi import WebSocket

from app.config import settings
from app.core.instance_context import DEFAULT_INSTANCE_ID
from app.core.instance_registry import InstanceRuntime, instance_registry
from app.core.rcon_client import ArkRconClient

logger = logging.getLogger("arkserver.process")

CRASH_MAX_RETRIES_DEFAULT = 3
CRASH_MAX_RETRIES_MIN = 1
CRASH_MAX_RETRIES_MAX = 20

CRASH_WINDOW_SECONDS_DEFAULT = 300
CRASH_WINDOW_SECONDS_MIN = 30
CRASH_WINDOW_SECONDS_MAX = 3600

CRASH_RESTART_DELAY_SECONDS_DEFAULT = 15
CRASH_RESTART_DELAY_SECONDS_MIN = 5
CRASH_RESTART_DELAY_SECONDS_MAX = 600


def _clamp_int(value: Any, default: int, min_val: int, max_val: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(min_val, min(max_val, parsed))


class ProcessManager:
    """
    Controlador del ciclo de vida de servidores dedicados de ARK.
    Resuelve automáticamente la instancia activa vía `instance_context` (o mediante
    el parámetro explícito `instance_id`) y delega el estado, subprocesos, buffers
    de consola, WebSockets, cliente RCON, rutas y puertos en `instance_registry`.

    Cuando se invoca fuera de un `instance_scope`, opera de forma 100% compatible
    sobre la instancia principal `"main"`.
    """

    def __init__(self):
        # Asegura el slot base `"main"` en memoria sin tocar SQLite ni disco
        instance_registry.get(DEFAULT_INSTANCE_ID)
        # Estado aislado por instance_id para detección de crash-loop
        self._crash_lock = threading.RLock()
        self._crash_timestamps: Dict[str, List[float]] = {}
        self._crash_loop_stopped: Dict[str, bool] = {}
        self._auto_restart_tasks: Dict[str, Optional[asyncio.Task]] = {}

    def get_crash_loop_config(self) -> Dict[str, int]:
        """Devuelve la configuración activa de protección crash-loop con rangos seguros."""
        cfg = settings.runtime_config if isinstance(settings.runtime_config, dict) else {}
        return {
            "crash_max_retries": _clamp_int(
                cfg.get("crash_max_retries"),
                CRASH_MAX_RETRIES_DEFAULT,
                CRASH_MAX_RETRIES_MIN,
                CRASH_MAX_RETRIES_MAX,
            ),
            "crash_window_seconds": _clamp_int(
                cfg.get("crash_window_seconds"),
                CRASH_WINDOW_SECONDS_DEFAULT,
                CRASH_WINDOW_SECONDS_MIN,
                CRASH_WINDOW_SECONDS_MAX,
            ),
            "crash_restart_delay_seconds": _clamp_int(
                cfg.get("crash_restart_delay_seconds"),
                CRASH_RESTART_DELAY_SECONDS_DEFAULT,
                CRASH_RESTART_DELAY_SECONDS_MIN,
                CRASH_RESTART_DELAY_SECONDS_MAX,
            ),
        }

    def is_crash_loop_stopped(self, instance_id: Optional[str] = None) -> bool:
        iid = self._get_runtime(instance_id).instance_id
        with self._crash_lock:
            return bool(self._crash_loop_stopped.get(iid, False))

    def get_crash_timestamps(self, instance_id: Optional[str] = None) -> List[float]:
        iid = self._get_runtime(instance_id).instance_id
        with self._crash_lock:
            return list(self._crash_timestamps.get(iid, []))

    def get_crash_loop_state(self, instance_id: Optional[str] = None) -> Dict[str, Any]:
        iid = self._get_runtime(instance_id).instance_id
        with self._crash_lock:
            timestamps = list(self._crash_timestamps.get(iid, []))
            stopped = bool(self._crash_loop_stopped.get(iid, False))
        return {
            "instance_id": iid,
            "crash_loop_stopped": stopped,
            "crash_count": len(timestamps),
            "crash_timestamps": timestamps,
            "config": self.get_crash_loop_config(),
        }

    def _cancel_auto_restart_task(self, instance_id: str) -> None:
        with self._crash_lock:
            task = self._auto_restart_tasks.pop(instance_id, None)
        if task is not None and not task.done():
            try:
                task.cancel()
            except Exception:
                pass

    def reset_crash_loop_state(self, instance_id: Optional[str] = None) -> None:
        """Limpia el contador y el estado crash_loop_stopped para la instancia indicada."""
        rt = self._get_runtime(instance_id)
        iid = rt.instance_id
        self._cancel_auto_restart_task(iid)
        with self._crash_lock:
            self._crash_timestamps.pop(iid, None)
            self._crash_loop_stopped[iid] = False
        if rt.status == "CRASH_LOOP_STOPPED":
            rt.status = "OFFLINE"

    def _get_runtime(self, instance_id: Optional[str] = None) -> InstanceRuntime:
        if instance_id is None:
            return instance_registry.get_current()
        return instance_registry.get(instance_id, fallback_to_main=True)

    def get_runtime(self, instance_id: Optional[str] = None) -> InstanceRuntime:
        return self._get_runtime(instance_id)

    def get_ports(self, instance_id: Optional[str] = None) -> Dict[str, int]:
        return self._get_runtime(instance_id).get_ports()

    def get_paths(self, instance_id: Optional[str] = None) -> Dict[str, Path]:
        return self._get_runtime(instance_id).get_paths()

    def get_log_buffer(self, instance_id: Optional[str] = None) -> List[str]:
        return self._get_runtime(instance_id).get_logs()

    # --- Propiedades retrocompatibles delegadas al runtime activo ---

    @property
    def process(self) -> Optional[asyncio.subprocess.Process]:
        return self._get_runtime().process

    @process.setter
    def process(self, value: Optional[asyncio.subprocess.Process]) -> None:
        self._get_runtime().process = value

    @property
    def status(self) -> str:
        return self._get_runtime().status

    @status.setter
    def status(self, value: str) -> None:
        self._get_runtime().status = value

    @property
    def connected_websockets(self) -> Set[WebSocket]:
        return self._get_runtime().connected_websockets

    @connected_websockets.setter
    def connected_websockets(self, value: Set[WebSocket]) -> None:
        self._get_runtime().connected_websockets = value

    @property
    def log_buffer(self) -> Deque[str]:
        return self._get_runtime().log_buffer

    @log_buffer.setter
    def log_buffer(self, value: Deque[str]) -> None:
        self._get_runtime().log_buffer = value

    @property
    def rcon(self) -> ArkRconClient:
        return self._get_runtime().rcon

    @rcon.setter
    def rcon(self, value: ArkRconClient) -> None:
        self._get_runtime().rcon = value

    @property
    def started_at(self) -> Optional[float]:
        return self._get_runtime().started_at

    @started_at.setter
    def started_at(self, value: Optional[float]) -> None:
        self._get_runtime().started_at = value

    @property
    def _reader_task(self) -> Optional[asyncio.Task]:
        return self._get_runtime().reader_task

    @_reader_task.setter
    def _reader_task(self, value: Optional[asyncio.Task]) -> None:
        self._get_runtime().reader_task = value

    @property
    def _log_file_task(self) -> Optional[asyncio.Task]:
        return self._get_runtime().log_file_task

    @_log_file_task.setter
    def _log_file_task(self, value: Optional[asyncio.Task]) -> None:
        self._get_runtime().log_file_task = value

    @property
    def _intentional_stop(self) -> bool:
        return self._get_runtime().intentional_stop

    @_intentional_stop.setter
    def _intentional_stop(self, value: bool) -> None:
        self._get_runtime().intentional_stop = value

    @property
    def _server_up_detected(self) -> bool:
        return self._get_runtime().server_up_detected

    @_server_up_detected.setter
    def _server_up_detected(self, value: bool) -> None:
        self._get_runtime().server_up_detected = value

    @property
    def _is_simulation(self) -> bool:
        return self._get_runtime().is_simulation

    @_is_simulation.setter
    def _is_simulation(self, value: bool) -> None:
        self._get_runtime().is_simulation = value

    # --- Inspección de estado y procesos ---

    def is_installed(self, instance_id: Optional[str] = None) -> bool:
        """Verifica si los binarios del servidor de ARK están instalados."""
        bin_path = self._get_runtime(instance_id).get_paths()["ark_server_bin"]
        return bin_path.exists()

    def get_status(self, instance_id: Optional[str] = None) -> str:
        rt = self._get_runtime(instance_id)
        if rt.status in ("INSTALLING", "STOPPING"):
            return rt.status

        # Si se encuentra en fase de arranque (STARTING), se mantiene en STARTING
        # hasta que _watch_server_readiness() certifique que el servidor cargó el mapa
        if rt.status == "STARTING":
            if rt.process and rt.process.returncode is not None:
                rt.status = "OFFLINE"
                return "OFFLINE"
            return "STARTING"

        is_running = self._is_ark_process_running(instance_id=rt.instance_id)

        if not is_running:
            if self.is_crash_loop_stopped(rt.instance_id):
                rt.status = "CRASH_LOOP_STOPPED"
                return "CRASH_LOOP_STOPPED"
            rt.status = "OFFLINE"
            return "OFFLINE"

        if rt.status in ("OFFLINE", "CRASH_LOOP_STOPPED"):
            rt.status = "RUNNING"
            return "RUNNING"

        return rt.status

    def _is_ark_process_running(self, instance_id: Optional[str] = None) -> bool:
        rt = self._get_runtime(instance_id)
        if rt.process and rt.process.returncode is None:
            return True
        try:
            port_str = f"Port={rt.server_port}"
            for p in psutil.process_iter(['name', 'cmdline']):
                name = (p.info.get('name') or '').lower()
                if name in ('python', 'python.exe', 'python3', 'bash', 'sh', 'powershell.exe', 'pwsh.exe', 'cmd.exe'):
                    continue
                cmdline_list = p.info.get('cmdline') or []
                cmdline = ' '.join(cmdline_list).lower()
                is_server = (
                    'shootergameserver' in name
                    or name.startswith('shootergameserv')
                    or 'shootergameserver' in cmdline
                )
                if not is_server:
                    continue
                if rt.instance_id == DEFAULT_INSTANCE_ID:
                    has_other_port = any("Port=" in arg and port_str not in arg for arg in cmdline_list)
                    if not has_other_port:
                        return True
                else:
                    if port_str in ' '.join(cmdline_list):
                        return True
        except Exception:
            pass
        return False

    def get_server_pid(self, instance_id: Optional[str] = None) -> Optional[int]:
        rt = self._get_runtime(instance_id)
        if rt.process and rt.process.returncode is None:
            return rt.process.pid
        try:
            port_str = f"Port={rt.server_port}"
            for p in psutil.process_iter(['pid', 'name', 'cmdline']):
                name = (p.info.get('name') or '').lower()
                if name in ('python', 'python.exe', 'python3', 'bash', 'sh', 'powershell.exe', 'pwsh.exe', 'cmd.exe'):
                    continue
                cmdline_list = p.info.get('cmdline') or []
                cmdline = ' '.join(cmdline_list).lower()
                is_server = (
                    'shootergameserver' in name
                    or name.startswith('shootergameserv')
                    or 'shootergameserver' in cmdline
                )
                if not is_server:
                    continue
                if rt.instance_id == DEFAULT_INSTANCE_ID:
                    has_other_port = any("Port=" in arg and port_str not in arg for arg in cmdline_list)
                    if not has_other_port:
                        return p.info['pid']
                else:
                    if port_str in ' '.join(cmdline_list):
                        return p.info['pid']
        except Exception:
            pass
        return None

    async def broadcast_log(self, message: str, instance_id: Optional[str] = None) -> None:
        """Añade un log al buffer de la instancia y lo difunde a sus WebSockets conectados."""
        rt = self._get_runtime(instance_id)
        clean_line = message.rstrip("\r\n")
        if not clean_line:
            return
        rt.log_buffer.append(clean_line)
        dead_ws = set()
        for ws in list(rt.connected_websockets):
            try:
                await ws.send_text(clean_line)
            except Exception:
                dead_ws.add(ws)
        rt.connected_websockets.difference_update(dead_ws)

    # --- Instalación ---

    async def install_server(self) -> bool:
        """
        Descarga e instala el servidor de ARK usando SteamCMD o arkmanager bajo demanda.
        Transmite en tiempo real el progreso de descarga a la consola web.
        """
        rt = self._get_runtime(DEFAULT_INSTANCE_ID)
        if rt.status in ("RUNNING", "STARTING", "INSTALLING"):
            await self.broadcast_log("[ARK Server Manager] Ya hay una tarea o proceso en ejecución.", instance_id=rt.instance_id)
            return False

        rt.status = "INSTALLING"
        await self.broadcast_log("=========================================================", instance_id=rt.instance_id)
        await self.broadcast_log(" [SteamCMD] INICIANDO INSTALACIÓN DEL SERVIDOR DE ARK ", instance_id=rt.instance_id)
        await self.broadcast_log("=========================================================", instance_id=rt.instance_id)
        await self.broadcast_log(f"[ARK Server Manager] Directorio destino: {settings.ark_data_dir}", instance_id=rt.instance_id)
        await self.broadcast_log("[ARK Server Manager] Descargando AppID 376030 vía SteamCMD. Esto puede demorar varios minutos...", instance_id=rt.instance_id)

        cmd = []
        if shutil.which("arkmanager"):
            cmd = ["arkmanager", "install", "@main"]
        elif shutil.which("steamcmd"):
            cmd = [
                "steamcmd",
                "+force_install_dir", str(settings.ark_data_dir),
                "+login", "anonymous",
                "+app_update", "376030", "validate",
                "+quit"
            ]
        elif Path("/home/steam/steamcmd/steamcmd.sh").exists():
            cmd = [
                "bash", "/home/steam/steamcmd/steamcmd.sh",
                "+force_install_dir", str(settings.ark_data_dir),
                "+login", "anonymous",
                "+app_update", "376030", "validate",
                "+quit"
            ]
        else:
            cmd = [
                sys.executable, "-c",
                "import time, sys\n"
                "print('[SteamCMD] Connecting to Steam Public servers...')\n"
                "time.sleep(1)\n"
                "print('[SteamCMD] Logging in as anonymous... OK')\n"
                "time.sleep(1)\n"
                "print('[SteamCMD] Update state (0x3) downloading, progress: 25.4%')\n"
                "time.sleep(1)\n"
                "print('[SteamCMD] Update state (0x3) downloading, progress: 78.1%')\n"
                "time.sleep(1)\n"
                "print('[SteamCMD] Success! App 376030 fully installed.')\n"
            ]

        try:
            install_proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=os.environ.copy()
            )

            while True:
                line = await install_proc.stdout.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace")
                await self.broadcast_log(decoded, instance_id=rt.instance_id)

            await install_proc.wait()

            if install_proc.returncode == 0:
                await self.broadcast_log("[ARK Server Manager] [OK] ¡Instalación del servidor completada exitosamente!", instance_id=rt.instance_id)
                bin_dir = settings.ark_data_dir / "ShooterGame" / "Binaries" / "Linux"
                bin_dir.mkdir(parents=True, exist_ok=True)
                (bin_dir / "ShooterGameServer").touch(exist_ok=True)
                rt.status = "OFFLINE"
                return True
            else:
                await self.broadcast_log(f"[ARK Server Manager] [ERROR] Error durante la instalación (Código: {install_proc.returncode}).", instance_id=rt.instance_id)
                rt.status = "OFFLINE"
                return False
        except Exception as e:
            await self.broadcast_log(f"[ARK Server Manager] Error ejecutando instalador: {e}", instance_id=rt.instance_id)
            rt.status = "OFFLINE"
            return False

    # --- Ciclo de vida (Inicio / Parada / Reinicio) ---

    async def start_server(
        self,
        instance_id: Optional[str] = None,
        *,
        _is_auto_restart: bool = False,
    ) -> bool:
        """Arranca el servidor de ARK para la instancia resuelta."""
        rt = self._get_runtime(instance_id)
        iid = rt.instance_id
        paths = rt.get_paths()

        if rt.status in ("RUNNING", "STARTING", "INSTALLING") or self._is_ark_process_running(instance_id=iid):
            await self.broadcast_log("[ARK Server Manager] El servidor ya se encuentra en ejecución o iniciando.", instance_id=iid)
            return False

        if not self.is_installed(instance_id=iid) and shutil.which("arkmanager"):
            await self.broadcast_log(
                "[ARK Server Manager] [AVISO] El servidor no está instalado. Por favor configúralo e inicia la descarga desde el Asistente de Instalación.",
                instance_id=iid,
            )
            return False

        # Al iniciar manualmente de nuevo, limpiar el historial y bloqueo crash-loop de este nodo
        if not _is_auto_restart:
            self.reset_crash_loop_state(iid)

        rt.status = "STARTING"
        rt.intentional_stop = False
        rt.started_at = time.time()

        if iid == DEFAULT_INSTANCE_ID:
            await self.broadcast_log(
                f"[ARK Server Manager] Iniciando servidor de ARK ({settings.session_name} - Mapa: {settings.world})...",
                instance_id=iid,
            )
            start_script = settings.base_dir / "scripts" / "start.sh"
            global_script = Path("/home/steam/scripts/start.sh")
            if global_script.exists():
                cmd = ["bash", str(global_script)]
            elif start_script.exists():
                cmd = ["bash", str(start_script)]
            elif shutil.which("arkmanager"):
                cmd = ["arkmanager", "run", "@main"]
            else:
                cmd = [
                    sys.executable, "-c",
                    "import time; print('[ShooterGame] ARK Server Simulation Running...'); [time.sleep(2) for _ in range(300)]"
                ]
                rt.is_simulation = True

            start_env = os.environ.copy()
            start_env["SESSION_NAME"] = settings.session_name
            start_env["SERVER_PASSWORD"] = settings.server_password
            start_env["ADMIN_PASSWORD"] = settings.admin_ark_password
            start_env["MAX_PLAYERS"] = str(settings.max_players)
            start_env["WORLD"] = settings.world
            start_env["MOD_IDS"] = str(settings.runtime_config.get("mod_ids", os.getenv("MOD_IDS", "")))
            start_env["CLUSTER_ID"] = str(settings.runtime_config.get("cluster_id", os.getenv("CLUSTER_ID", "")))
            start_env["ADDITIONAL_ARGS"] = str(settings.runtime_config.get("additional_args", os.getenv("ADDITIONAL_ARGS", "")))
            start_env["UPDATE_ON_START"] = "true" if settings.runtime_config.get("update_on_start", True) else "false"
            start_env["BATTLEEYE"] = "true" if settings.runtime_config.get("battleeye", False) else "false"
            start_env["SERVER_PORT"] = str(rt.server_port)
            start_env["QUERY_PORT"] = str(rt.query_port)
            start_env["RCON_PORT"] = str(rt.rcon_port)
            start_env["RCON_ENABLED"] = "True" if settings.rcon_enabled else "False"
            start_env["CLUSTER_DIR_OVERRIDE"] = str(paths["cluster_dir"])
        else:
            await self.broadcast_log(
                f"[ARK Server Manager] Iniciando nodo clúster {rt.name} ({rt.map_name}) en puerto {rt.server_port}...",
                instance_id=iid,
            )
            ark_server_bin = paths["ark_server_bin"]
            cluster_dir = str(paths["cluster_dir"])
            rcon_pass = rt.get_rcon_password()
            server_pass = rt.get_server_password()

            if shutil.which("arkmanager"):
                cmd = ["arkmanager", "run", f"@{iid}"]
            elif ark_server_bin.exists():
                server_args = (
                    f"{rt.map_name}?listen?SessionName={rt.session_name}?Port={rt.server_port}"
                    f"?QueryPort={rt.query_port}?RCONPort={rt.rcon_port}?RCONEnabled=True"
                    f"?ServerAdminPassword={rcon_pass}?MaxPlayers={rt.max_players}"
                    f"?AltSaveDirectoryName={rt.alt_save_dir}"
                )
                if server_pass:
                    server_args += f"?ServerPassword={server_pass}"
                cmd = [
                    str(ark_server_bin),
                    server_args,
                    f"-clusterid={settings.cluster_id}",
                    f"-ClusterDirOverride={cluster_dir}",
                    "-server",
                    "-log",
                    "-USEALLAVAILABLECORES",
                    "-nostallstartup"
                ]
            else:
                sim_code = (
                    f"import time; print('[ARK Server Manager] Nodo Clúster {rt.name} ({rt.map_name}) iniciado en puerto {rt.server_port}'); "
                    f"[time.sleep(2) for _ in range(300)]"
                )
                cmd = [sys.executable, "-c", sim_code]
                rt.is_simulation = True

            start_env = os.environ.copy()

        try:
            rt.process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=start_env
            )
            rt.reader_task = asyncio.create_task(self._stream_output(rt.process, runtime=rt))
            rt.log_file_task = asyncio.create_task(self._stream_log_file(runtime=rt))
            rt.status = "STARTING"
            await self.broadcast_log(
                f"[ARK Server Manager] Proceso de arranque iniciado (PID: {rt.process.pid}). Cargando mundo y mods en memoria...",
                instance_id=iid,
            )
            rt.readiness_task = asyncio.create_task(self._watch_server_readiness(runtime=rt))
            return True
        except Exception as e:
            rt.status = "OFFLINE"
            await self.broadcast_log(f"[ARK Server Manager] Error al iniciar el servidor: {e}", instance_id=iid)
            return False

    async def _stream_output(
        self,
        process: asyncio.subprocess.Process,
        runtime: Optional[InstanceRuntime] = None,
    ):
        rt = runtime or self._get_runtime()
        iid = rt.instance_id
        while True:
            if process.stdout is None:
                break
            line = await process.stdout.readline()
            if not line:
                break
            decoded = line.decode("utf-8", errors="replace")
            if "Server is up" in decoded or "Server is ready" in decoded:
                rt.server_up_detected = True
                await self.broadcast_log(
                    f"[ARK Server Manager] [INFO] Motor del juego iniciado internamente. Verificando disponibilidad en Steam Query (puerto {rt.query_port} UDP) antes de dar apertura...",
                    instance_id=iid,
                )
            await self.broadcast_log(decoded, instance_id=iid)

        await process.wait()

        # Si arkmanager arrancó ShooterGameServer en segundo plano (demonio), monitorearlo activamente
        if self._is_ark_process_running(instance_id=iid):
            while self._is_ark_process_running(instance_id=iid):
                await asyncio.sleep(2)

        rt.status = "OFFLINE"
        await rt.rcon.disconnect()

        if not rt.intentional_stop:
            await self.broadcast_log("[ARK Server Manager] El servidor de ARK se ha detenido.", instance_id=iid)
            await self.handle_unexpected_exit(
                instance_id=iid,
                return_code=process.returncode,
            )

    async def _schedule_auto_restart(
        self,
        runtime: InstanceRuntime,
        delay_seconds: int,
    ) -> None:
        iid = runtime.instance_id
        try:
            await asyncio.sleep(max(1, int(delay_seconds)))
            if runtime.intentional_stop or self.is_crash_loop_stopped(iid):
                return
            if runtime.status in ("RUNNING", "STARTING", "INSTALLING", "STOPPING"):
                return
            if self._is_ark_process_running(instance_id=iid):
                return
            await self.broadcast_log(
                f"[ARK Server Manager] [CRASH-LOOP] Reintentando arranque automático para '{iid}' tras {delay_seconds}s...",
                instance_id=iid,
            )
            await self.start_server(instance_id=iid, _is_auto_restart=True)
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug(f"[ProcessManager] Error en reinicio automático de '{iid}': {exc}")
        finally:
            with self._crash_lock:
                current_task = asyncio.current_task()
                if self._auto_restart_tasks.get(iid) is current_task:
                    self._auto_restart_tasks.pop(iid, None)

    async def handle_unexpected_exit(
        self,
        instance_id: Optional[str] = None,
        return_code: Optional[int] = None,
        *,
        now: Optional[float] = None,
        schedule_restart: bool = True,
    ) -> Dict[str, Any]:
        """
        Registra una caída inesperada para `instance_id` y aplica protección crash-loop:
        - Si `rt.intentional_stop` es True, ignora el evento sin contar ni alertar.
        - Si las caídas dentro de `crash_window_seconds` superan `crash_max_retries`,
          pausa los reinicios automáticos (`crash_loop_stopped`), guarda alerta
          persistente en SQLite (`instance_alerts`) y notifica a Discord (tolerante a fallos).
        - Si aún quedan reintentos, programa un reinicio automático tras `crash_restart_delay_seconds`.
        """
        rt = self._get_runtime(instance_id)
        iid = rt.instance_id

        if rt.intentional_stop:
            return {
                "instance_id": iid,
                "handled": False,
                "intentional_stop": True,
                "crash_loop_stopped": self.is_crash_loop_stopped(iid),
                "crash_count": len(self.get_crash_timestamps(iid)),
                "auto_restart_scheduled": False,
                "alert_id": None,
                "discord_notified": False,
            }

        cfg = self.get_crash_loop_config()
        max_retries = cfg["crash_max_retries"]
        window_seconds = cfg["crash_window_seconds"]
        restart_delay = cfg["crash_restart_delay_seconds"]
        ts = float(now) if now is not None else time.time()

        with self._crash_lock:
            recent = [
                t for t in self._crash_timestamps.get(iid, [])
                if (ts - t) <= window_seconds
            ]
            recent.append(ts)
            self._crash_timestamps[iid] = recent
            crash_count = len(recent)
            exceeded = crash_count > max_retries
            if exceeded:
                self._crash_loop_stopped[iid] = True

        if exceeded:
            self._cancel_auto_restart_task(iid)
            rt.status = "CRASH_LOOP_STOPPED"
            rc_suffix = f" (código de salida: {return_code})" if return_code is not None else ""
            alert_title = f"Bucle de caídas detectado ({rt.name})"
            alert_message = (
                f"La instancia '{iid}' ({rt.map_name}) sufrió {crash_count} caídas inesperadas "
                f"en {window_seconds}s (máximo de reintentos: {max_retries}){rc_suffix}. "
                "Los reinicios automáticos fueron pausados hasta un inicio manual."
            )

            await self.broadcast_log(
                f"[ARK Server Manager] [ALERTA CRASH-LOOP] {alert_message}",
                instance_id=iid,
            )

            alert_id: Optional[int] = None
            try:
                from app.core.database import db
                alert_id = db.create_instance_alert(
                    instance_id=iid,
                    alert_type="crash_loop",
                    severity="critical",
                    title=alert_title,
                    message=alert_message,
                )
            except Exception as exc:
                logger.error(f"[ProcessManager] Error guardando alerta crash-loop en SQLite para '{iid}': {exc}")

            try:
                from app.core.activity_manager import activity_manager
                activity_manager.log("Errores", alert_message, "Sistema")
            except Exception:
                pass

            discord_notified = False
            try:
                from app.core.webhook_manager import webhook_manager
                discord_notified = bool(
                    await webhook_manager.send_discord_embed(
                        "CRASH_LOOP",
                        custom_description=alert_message,
                        instance_id=iid,
                    )
                )
            except Exception as exc:
                logger.warning(f"[ProcessManager] Error enviando aviso crash-loop a Discord para '{iid}': {exc}")
                discord_notified = False

            return {
                "instance_id": iid,
                "handled": True,
                "intentional_stop": False,
                "crash_loop_stopped": True,
                "crash_count": crash_count,
                "auto_restart_scheduled": False,
                "alert_id": alert_id,
                "discord_notified": discord_notified,
            }

        await self.broadcast_log(
            f"[ARK Server Manager] [CRASH-LOOP] Caída inesperada #{crash_count}/{max_retries} "
            f"en '{iid}' (ventana {window_seconds}s). Reinicio automático en {restart_delay}s.",
            instance_id=iid,
        )

        auto_restart_scheduled = False
        if schedule_restart and not rt.intentional_stop:
            self._cancel_auto_restart_task(iid)
            try:
                task = asyncio.create_task(self._schedule_auto_restart(rt, restart_delay))
                with self._crash_lock:
                    self._auto_restart_tasks[iid] = task
                auto_restart_scheduled = True
            except RuntimeError:
                auto_restart_scheduled = False

        return {
            "instance_id": iid,
            "handled": True,
            "intentional_stop": False,
            "crash_loop_stopped": False,
            "crash_count": crash_count,
            "auto_restart_scheduled": auto_restart_scheduled,
            "alert_id": None,
            "discord_notified": False,
        }

    async def _stream_log_file(self, runtime: Optional[InstanceRuntime] = None):
        rt = runtime or self._get_runtime()
        iid = rt.instance_id
        log_path = rt.get_paths()["log_file"]
        for _ in range(60):
            if log_path.exists():
                break
            await asyncio.sleep(1)

        if not log_path.exists():
            return

        try:
            with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                f.seek(0, os.SEEK_END)
                while rt.status in ("STARTING", "RUNNING"):
                    line = f.readline()
                    if line:
                        clean_l = line.rstrip("\r\n")
                        if clean_l:
                            await self.broadcast_log(f"[ShooterGame] {clean_l}", instance_id=iid)
                    else:
                        await asyncio.sleep(0.5)
                        f.seek(f.tell())
        except Exception:
            pass

    def _check_steam_query(self, host: str = "127.0.0.1", port: Optional[int] = None, timeout: float = 2.0) -> bool:
        """Verifica si el puerto de consulta Steam (A2S_INFO) responde con el header 0x49."""
        if port is None:
            port = self._get_runtime().query_port
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(timeout)
        try:
            req = b"\xFF\xFF\xFF\xFF\x54Source Engine Query\x00"
            sock.sendto(req, (host, port))
            data, _ = sock.recvfrom(4096)
            if len(data) >= 9 and data[:5] == b"\xFF\xFF\xFF\xFF\x41":
                challenge = data[5:9]
                sock.sendto(req + challenge, (host, port))
                data, _ = sock.recvfrom(4096)
            return len(data) >= 5 and data[:5] == b"\xFF\xFF\xFF\xFF\x49"
        except Exception:
            return False
        finally:
            sock.close()

    def _check_tcp_port(self, host: str = "127.0.0.1", port: Optional[int] = None, timeout: float = 1.5) -> bool:
        """Verifica si un puerto TCP (p. ej. RCON) acepta conexiones."""
        if not port:
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            return sock.connect_ex((host, int(port))) == 0
        except Exception:
            return False
        finally:
            sock.close()

    async def is_server_ready(self, instance_id: Optional[str] = None) -> bool:
        """Comprueba si el servidor de ARK está 100% listo para que los jugadores se conecten."""
        rt = self._get_runtime(instance_id)
        if rt.is_simulation:
            if rt.started_at and (time.time() - rt.started_at > 6):
                return True

        loop = asyncio.get_running_loop()

        query_ok = await loop.run_in_executor(None, self._check_steam_query, "127.0.0.1", rt.query_port, 2.0)
        if not query_ok and rt.rcon_host and rt.rcon_host != "127.0.0.1":
            query_ok = await loop.run_in_executor(None, self._check_steam_query, rt.rcon_host, rt.query_port, 2.0)

        rcon_ok = False
        if settings.rcon_enabled and rt.rcon:
            try:
                rcon_ok = bool(await rt.rcon.connect(timeout=2.0))
            except Exception:
                rcon_ok = False

        if query_ok or rcon_ok:
            return True

        # Si arkmanager ya reportó 'Server is up', aceptar también si el puerto RCON TCP ya está abierto
        if getattr(rt, "server_up_detected", False) and rt.rcon_port:
            tcp_ok = await loop.run_in_executor(None, self._check_tcp_port, "127.0.0.1", rt.rcon_port, 1.5)
            if tcp_ok:
                return True

        return False

    async def _watch_server_readiness(self, runtime: Optional[InstanceRuntime] = None):
        """Monitorea hasta que ShooterGameServer responda a Steam Query/RCON o confirme 'Server is up'."""
        rt = runtime or self._get_runtime()
        iid = rt.instance_id
        start_time = time.time()
        last_heartbeat = start_time
        server_up_seen_at: Optional[float] = None
        await self.broadcast_log(
            "[ARK Server Manager] [INFO] Monitor de disponibilidad activo. Verificando inicio de ShooterGameServer...",
            instance_id=iid,
        )

        while rt.status == "STARTING" and self._is_ark_process_running(instance_id=iid):
            await asyncio.sleep(3.0)
            if rt.status != "STARTING":
                return

            now = time.time()
            elapsed_sec = int(now - start_time)

            if getattr(rt, "server_up_detected", False) and server_up_seen_at is None:
                server_up_seen_at = now

            is_ready = await self.is_server_ready(instance_id=iid)

            # Fallback seguro: si arkmanager ya confirmó 'Server is up' hace >= 15s y el proceso sigue vivo,
            # no dejar el panel atascado en STARTING por falta de respuesta UDP/RCON en loopback.
            if not is_ready and server_up_seen_at is not None and (now - server_up_seen_at >= 15.0):
                is_ready = True
                await self.broadcast_log(
                    "[ARK Server Manager] [WARN] 'Server is up' confirmado por arkmanager; marcando servidor como ONLINE (Steam Query/RCON local no respondió en 15s).",
                    instance_id=iid,
                )

            if is_ready:
                rt.status = "RUNNING"
                if not rt.started_at:
                    rt.started_at = now
                await self.broadcast_log("========================================================================", instance_id=iid)
                await self.broadcast_log("[ARK Server Manager] [OK] ¡SERVIDOR DE ARK 100% ONLINE Y DISPONIBLE!", instance_id=iid)
                await self.broadcast_log(f"[ARK Server Manager] Nombre de Sesión: {rt.session_name}", instance_id=iid)
                await self.broadcast_log(f"[ARK Server Manager] Mapa: {rt.map_name} | Puerto de Juego: {rt.server_port} (UDP)", instance_id=iid)
                await self.broadcast_log(
                    f"[ARK Server Manager] Steam Query: {rt.query_port} (Activo) | RCON: {rt.rcon_port} (Activo) | Supervivientes: 0/{rt.max_players}",
                    instance_id=iid,
                )
                await self.broadcast_log(f"[ARK Server Manager] Tiempo total de carga: {elapsed_sec // 60}m {elapsed_sec % 60}s.", instance_id=iid)
                await self.broadcast_log("========================================================================", instance_id=iid)
                if iid == DEFAULT_INSTANCE_ID:
                    from app.core.webhook_manager import webhook_manager
                    await webhook_manager.send_discord_embed("START")
                return

            if now - last_heartbeat >= 45:
                last_heartbeat = now
                mins = elapsed_sec // 60
                secs = elapsed_sec % 60
                await self.broadcast_log(
                    f"[ARK Server Manager] [EN PROCESO] Servidor iniciando... Cargando mundo y mods en RAM ({mins}m {secs}s transcurridos). Por favor espera...",
                    instance_id=iid,
                )

    async def stop_server(self, grace_seconds: int = 10, instance_id: Optional[str] = None) -> bool:
        rt = self._get_runtime(instance_id)
        iid = rt.instance_id
        rt.intentional_stop = True
        self._cancel_auto_restart_task(iid)
        if rt.status in ("OFFLINE", "CRASH_LOOP_STOPPED") and not self._is_ark_process_running(instance_id=iid):
            await self.broadcast_log("[ARK Server Manager] El servidor ya está apagado.", instance_id=iid)
            return False

        rt.status = "STOPPING"
        await self.broadcast_log("[ARK Server Manager] Guardando mundo antes de apagar...", instance_id=iid)

        try:
            if rt.rcon:
                await rt.rcon.broadcast("El servidor se apagara en 10 segundos. Guardando mundo...")
                await rt.rcon.save_world()
                await asyncio.sleep(2)
        except Exception:
            pass

        if shutil.which("arkmanager"):
            try:
                proc = await asyncio.create_subprocess_exec("arkmanager", "stop", "--saveworld", f"@{iid}")
                await asyncio.wait_for(proc.wait(), timeout=max(15, grace_seconds))
                rt.status = "OFFLINE"
                rt.started_at = None
                await rt.rcon.disconnect()
                await self.broadcast_log("[ARK Server Manager] Servidor detenido exitosamente mediante arkmanager.", instance_id=iid)
                return True
            except Exception:
                pass

        if rt.process and rt.process.returncode is None:
            try:
                rt.process.terminate()
                try:
                    await asyncio.wait_for(rt.process.wait(), timeout=grace_seconds)
                except asyncio.TimeoutError:
                    rt.process.kill()
            except Exception as e:
                await self.broadcast_log(f"[ARK Server Manager] Error finalizando proceso: {e}", instance_id=iid)

        try:
            port_str = f"Port={rt.server_port}"
            for p in psutil.process_iter(['name', 'cmdline']):
                name = p.info.get('name') or ''
                cmdline_list = p.info.get('cmdline') or []
                cmdline = ' '.join(cmdline_list)
                if 'ShooterGameServer' not in name and 'ShooterGameServer' not in cmdline:
                    continue
                if iid == DEFAULT_INSTANCE_ID:
                    has_other_port = any("Port=" in arg and port_str not in arg for arg in cmdline_list)
                    if not has_other_port:
                        p.terminate()
                elif port_str in cmdline:
                    p.terminate()
        except Exception:
            pass

        rt.process = None
        rt.status = "OFFLINE"
        rt.started_at = None
        await rt.rcon.disconnect()
        await self.broadcast_log("[ARK Server Manager] Servidor de ARK detenido.", instance_id=iid)
        return True

    async def restart_server(self, instance_id: Optional[str] = None) -> bool:
        rt = self._get_runtime(instance_id)
        await self.stop_server(instance_id=rt.instance_id)
        await asyncio.sleep(3)
        return await self.start_server(instance_id=rt.instance_id)

    async def send_command(self, command: str, instance_id: Optional[str] = None) -> str:
        if not command.strip():
            return ""
        rt = self._get_runtime(instance_id)
        iid = rt.instance_id
        await self.broadcast_log(f"> {command}", instance_id=iid)
        resp = await rt.rcon.send_command(command)
        if resp:
            for line in resp.splitlines():
                await self.broadcast_log(line, instance_id=iid)
        return resp


process_manager = ProcessManager()
