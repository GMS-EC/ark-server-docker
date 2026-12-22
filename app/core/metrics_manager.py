import os
import time
import asyncio
import threading
import psutil
from pathlib import Path
from collections import deque
from types import SimpleNamespace
from typing import Dict, Any, List, Optional, Set, Tuple

from app.config import settings
from app.core.process_manager import process_manager


def _is_loopback_nic(name: str) -> bool:
    low = str(name or "").strip().lower()
    if not low:
        return True
    return low == "lo" or low.startswith("lo:") or "loopback" in low


def _is_running_in_docker() -> bool:
    if os.name == "nt":
        return False
    try:
        if Path("/.dockerenv").exists():
            return True
    except OSError:
        pass
    try:
        cgroup = Path("/proc/1/cgroup")
        if cgroup.exists():
            txt = cgroup.read_text(encoding="utf-8", errors="ignore").lower()
            if any(tok in txt for tok in ("docker", "containerd", "kubepods", "podman")):
                return True
    except OSError:
        pass
    return False


def _is_isolated_container_network(pernic: Dict[str, Any]) -> bool:
    """Detecta si el proceso corre en un contenedor Docker con red aislada (bridge) y no en host."""
    if not pernic or not _is_running_in_docker():
        return False
    non_lo = [name for name in pernic.keys() if not _is_loopback_nic(name)]
    if not non_lo:
        return False
    # En network_mode: host suelen exponerse interfaces puente del anfitrión (docker0, br-*, veth*)
    for name in non_lo:
        low = name.lower()
        if low == "docker0" or low.startswith(("docker", "br-", "veth", "virbr")):
            return False
    return True


def _aggregate_nic_counters(
    pernic: Dict[str, Any],
    interface: Optional[str] = None,
) -> Tuple[Optional[Any], Optional[str]]:
    """Lee contadores de una interfaz específica o agrega interfaces no-loopback sin lanzar excepciones."""
    if not isinstance(pernic, dict) or not pernic:
        return None, None

    if interface:
        target = interface.strip()
        if not target or _is_loopback_nic(target):
            return None, None
        if target in pernic:
            return pernic[target], target
        low_target = target.lower()
        for name, cnt in pernic.items():
            if not _is_loopback_nic(name) and name.lower() == low_target:
                return cnt, name
        return None, None

    valid_items = [
        (name, cnt)
        for name, cnt in pernic.items()
        if not _is_loopback_nic(name) and cnt is not None
    ]
    if not valid_items:
        return None, None
    if len(valid_items) == 1:
        return valid_items[0][1], valid_items[0][0]

    valid_items.sort(key=lambda item: item[0])
    agg = SimpleNamespace(
        bytes_recv=sum(int(getattr(c, "bytes_recv", 0) or 0) for _, c in valid_items),
        bytes_sent=sum(int(getattr(c, "bytes_sent", 0) or 0) for _, c in valid_items),
        errin=sum(int(getattr(c, "errin", 0) or 0) for _, c in valid_items),
        errout=sum(int(getattr(c, "errout", 0) or 0) for _, c in valid_items),
        dropin=sum(int(getattr(c, "dropin", 0) or 0) for _, c in valid_items),
        dropout=sum(int(getattr(c, "dropout", 0) or 0) for _, c in valid_items),
    )
    return agg, ",".join(name for name, _ in valid_items)

def get_cgroup_memory_limit() -> Optional[int]:
    """Lee el límite de memoria asignado al contenedor en cgroups v2 o v1."""
    # 1. Cgroups v2
    cgroup2_max = Path("/sys/fs/cgroup/memory.max")
    if cgroup2_max.exists():
        try:
            val = cgroup2_max.read_text().strip()
            if val != "max" and val.isdigit():
                return int(val)
        except Exception:
            pass

    # 2. Cgroups v1
    cgroup1_limit = Path("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if cgroup1_limit.exists():
        try:
            val = int(cgroup1_limit.read_text().strip())
            if val < 10**15:  # Si no hay límite suele ser ~2^63 - 1
                return val
        except Exception:
            pass

    # 3. Fallback variable de entorno MEM_LIMIT (ej: 8192M, 8G, 8gb)
    mem_env = settings.mem_limit_bytes
    if mem_env and mem_env > 0:
        return mem_env

    return None


def get_cgroup_cpu_limit() -> Optional[float]:
    """Lee el límite de núcleos CPU asignado al contenedor en cgroups v2/v1 o `CPU_LIMIT`."""
    # 1. Cgroups v2: "<quota> <period>" o "max <period>"
    cgroup2_cpu = Path("/sys/fs/cgroup/cpu.max")
    if cgroup2_cpu.exists():
        try:
            parts = cgroup2_cpu.read_text().strip().split()
            if len(parts) == 2 and parts[0] != "max":
                quota = float(parts[0])
                period = float(parts[1])
                if quota > 0 and period > 0:
                    return round(quota / period, 2)
        except Exception:
            pass

    # 2. Cgroups v1
    q_path = Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us")
    p_path = Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
    if q_path.exists() and p_path.exists():
        try:
            quota = float(q_path.read_text().strip())
            period = float(p_path.read_text().strip())
            if quota > 0 and period > 0:
                return round(quota / period, 2)
        except Exception:
            pass

    # 3. Fallback variable de entorno CPU_LIMIT
    return settings.cpu_limit

def _read_cgroup_stat_field(stat_path: Path, keys: Tuple[str, ...]) -> int:
    """Lee un campo numérico de `memory.stat` (cgroups v2/v1), retornando 0 si no existe."""
    if not stat_path.exists():
        return 0
    try:
        for line in stat_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] in keys and parts[1].isdigit():
                return int(parts[1])
    except Exception:
        pass
    return 0


def get_cgroup_memory_usage() -> Optional[int]:
    """Lee el consumo real de memoria working-set del contenedor (igual que `docker stats`: excluye `inactive_file`)."""
    cgroup2_cur = Path("/sys/fs/cgroup/memory.current")
    if cgroup2_cur.exists():
        try:
            val = cgroup2_cur.read_text().strip()
            if val.isdigit():
                raw = int(val)
                inactive_file = _read_cgroup_stat_field(Path("/sys/fs/cgroup/memory.stat"), ("inactive_file",))
                return max(0, raw - inactive_file)
        except Exception:
            pass

    cgroup1_usage = Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if cgroup1_usage.exists():
        try:
            raw = int(cgroup1_usage.read_text().strip())
            inactive_file = _read_cgroup_stat_field(
                Path("/sys/fs/cgroup/memory/memory.stat"),
                ("total_inactive_file", "inactive_file"),
            )
            return max(0, raw - inactive_file)
        except Exception:
            pass

    return None

class MetricsManager:
    """
    Monitorea en tiempo real el consumo de CPU, Memoria RAM (respetando cgroups de Docker)
    y almacenamiento en disco del servidor y del contenedor.
    """
    def __init__(self, max_history: int = 60):
        self.max_history = max_history
        self.history: deque = deque(maxlen=max_history)
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self._proc_cache: Dict[int, psutil.Process] = {}
        self._panel_proc: Optional[psutil.Process] = None
        self._last_metrics: Optional[Dict[str, Any]] = None
        self._last_collected_at: float = 0.0
        self._metrics_lock = threading.Lock()
        # Red (RX/TX) para el Monitor global
        self.net_history: deque = deque(maxlen=360)
        self._net_lock = threading.Lock()
        self._net_last: Optional[Any] = None
        self._net_last_ts: float = 0.0
        self._net_start: Optional[Any] = None
        self._net_peak_rx: float = 0.0
        self._net_peak_tx: float = 0.0
        self._net_rx_bps: float = 0.0
        self._net_tx_bps: float = 0.0
        self._net_source: str = "app_http"
        self._net_interface: str = "asgi"
        # Contador ligero en memoria de tráfico HTTP/WebSocket propio del panel
        self._app_traffic_lock = threading.Lock()
        self._app_rx_bytes: int = 0
        self._app_tx_bytes: int = 0

    def start(self):
        if not self._running:
            self._running = True
            self._task = asyncio.create_task(self._poll_loop())

    def stop(self):
        self._running = False
        if self._task:
            self._task.cancel()

    async def _poll_loop(self):
        while self._running:
            try:
                data = await self.get_current_metrics_async()
                self.history.append({
                    "timestamp": time.strftime("%H:%M:%S"),
                    "cpu_percent": data["cpu_percent"],
                    "ram_used_gb": data["ram_used_gb"],
                    "ram_percent": data["ram_percent"],
                    "ark_ram_gb": data["ark_ram_gb"]
                })
                await asyncio.to_thread(self._sample_network)
            except Exception:
                pass
            await asyncio.sleep(2)

    def record_app_traffic(self, rx_bytes: int = 0, tx_bytes: int = 0) -> None:
        """Suma bytes de entrada/salida HTTP y WebSocket procesados por el panel (sin I/O ni SQLite)."""
        rx = int(rx_bytes) if rx_bytes and rx_bytes > 0 else 0
        tx = int(tx_bytes) if tx_bytes and tx_bytes > 0 else 0
        if rx == 0 and tx == 0:
            return
        with self._app_traffic_lock:
            self._app_rx_bytes += rx
            self._app_tx_bytes += tx

    def get_app_traffic_totals(self) -> Tuple[int, int]:
        with self._app_traffic_lock:
            return self._app_rx_bytes, self._app_tx_bytes

    def reset_app_traffic(self) -> None:
        with self._app_traffic_lock:
            self._app_rx_bytes = 0
            self._app_tx_bytes = 0

    def _reset_network_series_locked(self, source: str, interface: str) -> None:
        self._net_source = source
        self._net_interface = interface
        self._net_start = None
        self._net_last = None
        self._net_last_ts = 0.0
        self._net_peak_rx = 0.0
        self._net_peak_tx = 0.0
        self._net_rx_bps = 0.0
        self._net_tx_bps = 0.0
        self.net_history.clear()

    def _resolve_network_counters(self) -> Tuple[str, str, Any]:
        """Determina la fuente real de red (`app_http`, `container_nic` o `host_nic`) y sus contadores."""
        mode = settings.net_metrics_mode
        requested_iface = settings.net_interface
        app_rx, app_tx = self.get_app_traffic_totals()
        app_counter = SimpleNamespace(
            bytes_recv=app_rx,
            bytes_sent=app_tx,
            errin=0,
            errout=0,
            dropin=0,
            dropout=0,
        )

        if mode == "app_http":
            return "app_http", "asgi", app_counter

        pernic: Dict[str, Any] = {}
        try:
            raw_pernic = psutil.net_io_counters(pernic=True)
            if isinstance(raw_pernic, dict):
                pernic = raw_pernic
        except Exception:
            pernic = {}

        if requested_iface:
            cnt, matched = _aggregate_nic_counters(pernic, interface=requested_iface)
            if cnt is not None and matched:
                if mode == "host_nic":
                    return "host_nic", matched, cnt
                if mode == "container_nic" or _is_running_in_docker():
                    return "container_nic", matched, cnt
                return "host_nic", matched, cnt
            # Interfaz configurada inexistente o loopback: fallback seguro a contador de app sin fallar
            return "app_http", "asgi", app_counter

        if mode == "host_nic":
            cnt, matched = _aggregate_nic_counters(pernic, interface=None)
            if cnt is not None and matched:
                return "host_nic", matched, cnt
            return "app_http", "asgi", app_counter

        if mode == "container_nic" or _is_isolated_container_network(pernic):
            cnt, matched = _aggregate_nic_counters(pernic, interface=None)
            if cnt is not None and matched:
                return "container_nic", matched, cnt

        # Sin interfaz aislada (Windows/Linux local o network_mode: host): reportar tráfico exacto del panel
        return "app_http", "asgi", app_counter

    def _sample_network(self) -> None:
        """Calcula bytes/s de bajada (RX) y subida (TX) desde la fuente de red activa."""
        source, interface, counters = self._resolve_network_counters()
        if counters is None:
            return
        now = time.time()
        with self._net_lock:
            if source != self._net_source or interface != self._net_interface:
                self._reset_network_series_locked(source, interface)
            if self._net_start is None:
                if source == "app_http":
                    self._net_start = SimpleNamespace(bytes_recv=0, bytes_sent=0)
                else:
                    self._net_start = counters
            if self._net_last is not None and now > self._net_last_ts:
                dt = now - self._net_last_ts
                self._net_rx_bps = max(0.0, (counters.bytes_recv - self._net_last.bytes_recv) / dt)
                self._net_tx_bps = max(0.0, (counters.bytes_sent - self._net_last.bytes_sent) / dt)
                self._net_peak_rx = max(self._net_peak_rx, self._net_rx_bps)
                self._net_peak_tx = max(self._net_peak_tx, self._net_tx_bps)
                self.net_history.append({
                    "timestamp": time.strftime("%H:%M:%S"),
                    "rx_bps": round(self._net_rx_bps, 1),
                    "tx_bps": round(self._net_tx_bps, 1),
                })
            self._net_last = counters
            self._net_last_ts = now

    @staticmethod
    def _network_source_label(source: str, interface: str) -> str:
        if source == "container_nic":
            return f"Contenedor ({interface})"
        if source == "host_nic":
            return f"Host ({interface})"
        return "Panel HTTP/WS (solo app)"

    def get_network_stats(self) -> Dict[str, Any]:
        now = time.time()
        needs_sample = self._net_last is None or (now - self._net_last_ts >= 1.0)
        if not needs_sample:
            # Si cambió NET_INTERFACE o NET_METRICS_MODE en caliente, remuestrear de inmediato
            expected_mode = settings.net_metrics_mode
            expected_iface = settings.net_interface
            if expected_mode == "app_http" and self._net_source != "app_http":
                needs_sample = True
            elif expected_iface and expected_iface.lower() != self._net_interface.lower():
                needs_sample = True
        if needs_sample:
            self._sample_network()

        app_rx, app_tx = self.get_app_traffic_totals()
        with self._net_lock:
            source = self._net_source
            interface = self._net_interface
            start = self._net_start
            last = self._net_last
            if source == "app_http":
                total_rx = app_rx
                total_tx = app_tx
            else:
                total_rx = max(0, (last.bytes_recv - start.bytes_recv)) if (start and last) else 0
                total_tx = max(0, (last.bytes_sent - start.bytes_sent)) if (start and last) else 0
            samples = list(self.net_history)
            rx_bps = self._net_rx_bps
            tx_bps = self._net_tx_bps
            peak_rx = self._net_peak_rx
            peak_tx = self._net_peak_tx
            errors = int((getattr(last, "errin", 0) or 0) + (getattr(last, "errout", 0) or 0)) if last else 0
            drops = int((getattr(last, "dropin", 0) or 0) + (getattr(last, "dropout", 0) or 0)) if last else 0

        avg_rx = sum(s["rx_bps"] for s in samples) / len(samples) if samples else 0.0
        avg_tx = sum(s["tx_bps"] for s in samples) / len(samples) if samples else 0.0
        return {
            "source": source,
            "source_label": self._network_source_label(source, interface),
            "interface": interface,
            "scope": "app" if source in ("app_http", "container_nic") else "host",
            "rx_bps": round(rx_bps, 1),
            "tx_bps": round(tx_bps, 1),
            "peak_rx_bps": round(peak_rx, 1),
            "peak_tx_bps": round(peak_tx, 1),
            "avg_rx_bps": round(avg_rx, 1),
            "avg_tx_bps": round(avg_tx, 1),
            "total_rx_bytes": int(total_rx),
            "total_tx_bytes": int(total_tx),
            "app_http_rx_bytes": int(app_rx),
            "app_http_tx_bytes": int(app_tx),
            "errors": errors,
            "drops": drops,
            "history": samples,
        }

    def get_current_metrics(self) -> Dict[str, Any]:
        """Devuelve el estado actual de recursos con caché de intervalo mínimo para asegurar deltas precisos de CPU."""
        now = time.time()
        cached = self._last_metrics
        if cached is not None and (now - self._last_collected_at < 1.2):
            return cached
        with self._metrics_lock:
            now = time.time()
            if self._last_metrics is None or (now - self._last_collected_at >= 1.2):
                self._last_metrics = self._collect_metrics()
                self._last_collected_at = now
            return self._last_metrics

    async def get_current_metrics_async(self) -> Dict[str, Any]:
        """Versión no bloqueante para rutas `async def`: reutiliza caché caliente o ejecuta en `asyncio.to_thread`."""
        now = time.time()
        cached = self._last_metrics
        if cached is not None and (now - self._last_collected_at < 1.2):
            return cached
        return await asyncio.to_thread(self.get_current_metrics)

    def _collect_metrics(self) -> Dict[str, Any]:
        """Calcula el estado actual de recursos e inspecciona procesos de ARK."""
        vm = psutil.virtual_memory()
        cpu_pct = psutil.cpu_percent(interval=None)

        # 1. Medir memoria del contenedor respetando cgroups (límites de Docker / CasaOS)
        cgroup_limit = get_cgroup_memory_limit()
        cgroup_usage = get_cgroup_memory_usage()

        if cgroup_limit and cgroup_limit < vm.total:
            total_ram_bytes = cgroup_limit
            used_ram_bytes = cgroup_usage if cgroup_usage else min(vm.used, cgroup_limit)
        else:
            total_ram_bytes = vm.total
            used_ram_bytes = vm.used

        ram_total_gb = round(total_ram_bytes / (1024**3), 2)
        ram_used_gb = round(used_ram_bytes / (1024**3), 2)
        ram_pct = round((used_ram_bytes / total_ram_bytes) * 100, 1) if total_ram_bytes > 0 else 0.0

        # 2. Localizar procesos pertenecientes al servidor de ARK (runner y ShooterGameServer)
        target_pids: Set[int] = set()
        status = process_manager.get_status()

        if status not in ("OFFLINE", "INSTALLING"):
            # A) Árbol de procesos del subproceso runner de ARK (start.sh, arkmanager, steamcmd, ShooterGameServer)
            if process_manager.process and process_manager.process.returncode is None:
                runner_pid = process_manager.process.pid
                target_pids.add(runner_pid)
                try:
                    runner_proc = self._proc_cache.get(runner_pid) or psutil.Process(runner_pid)
                    for child in runner_proc.children(recursive=True):
                        target_pids.add(child.pid)
                except Exception:
                    pass

            # B) Búsqueda global en el sistema de procesos ShooterGameServer
            try:
                for p in psutil.process_iter(['pid', 'name', 'cmdline']):
                    pname = (p.info.get('name') or '').lower()
                    if pname in ('python', 'python.exe', 'python3', 'bash', 'sh', 'powershell.exe', 'pwsh.exe', 'cmd.exe'):
                        continue
                    pcmd = (' '.join(p.info.get('cmdline') or [])).lower()
                    is_server = 'shootergameserver' in pname or pname.startswith('shootergameserv') or 'shootergameserver' in pcmd
                    if is_server:
                        target_pids.add(p.info['pid'])
            except Exception:
                pass

        ark_ram_bytes = 0
        ark_raw_cpu = 0.0

        for pid in target_pids:
            try:
                if pid not in self._proc_cache:
                    proc = psutil.Process(pid)
                    proc.cpu_percent(interval=None)  # Inicializa el temporizador delta psutil
                    self._proc_cache[pid] = proc
                else:
                    proc = self._proc_cache[pid]

                minfo = proc.memory_info()
                if minfo:
                    ark_ram_bytes += minfo.rss

                c_cpu = proc.cpu_percent(interval=None)
                if c_cpu is not None and c_cpu > 0:
                    ark_raw_cpu += c_cpu
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
                self._proc_cache.pop(pid, None)

        # Limpiar del caché los procesos finalizados
        for cached_pid in list(self._proc_cache.keys()):
            if cached_pid not in target_pids:
                self._proc_cache.pop(cached_pid, None)

        # 3. Espacio en disco (volumen + uso real de la app vs cuota DISK_QUOTA_GB)
        disk_total_gb = 0.0
        disk_used_gb = 0.0
        disk_pct = 0.0
        try:
            disk = psutil.disk_usage(str(settings.ark_data_dir))
            disk_total_gb = round(disk.total / (1024**3), 1)
            disk_used_gb = round(disk.used / (1024**3), 1)
            disk_pct = disk.percent
        except Exception:
            pass

        app_disk_bytes = settings.get_app_disk_usage_bytes()
        app_disk_used_gb = round(app_disk_bytes / (1024**3), 2)
        disk_quota_gb = settings.disk_quota_gb
        if disk_quota_gb > 0:
            app_disk_pct = round(min(100.0, (app_disk_used_gb / disk_quota_gb) * 100.0), 1)
        elif disk_total_gb > 0:
            app_disk_pct = round(min(100.0, (app_disk_used_gb / disk_total_gb) * 100.0), 1)
        else:
            app_disk_pct = 0.0

        # 4. Uptime y cálculo de CPU de ARK respetando CPU_LIMIT / cgroups
        uptime_seconds = 0
        if process_manager.started_at and status == "RUNNING":
            uptime_seconds = int(time.time() - process_manager.started_at)

        host_cores = psutil.cpu_count() or 1
        cpu_limit_cores = get_cgroup_cpu_limit()
        effective_cores = min(float(host_cores), float(cpu_limit_cores)) if cpu_limit_cores and cpu_limit_cores > 0 else float(host_cores)
        num_cores = round(effective_cores, 2) if cpu_limit_cores else host_cores
        ark_cpu_pct = min(100.0, ark_raw_cpu / effective_cores)

        # Medir también el propio proceso del panel (sin incluir otros procesos del host)
        panel_ram_bytes = 0
        panel_raw_cpu = 0.0
        try:
            if self._panel_proc is None:
                self._panel_proc = psutil.Process(os.getpid())
                self._panel_proc.cpu_percent(interval=None)
            p_mem = self._panel_proc.memory_info()
            if p_mem:
                panel_ram_bytes = p_mem.rss
            p_cpu = self._panel_proc.cpu_percent(interval=None)
            if p_cpu is not None and p_cpu > 0:
                panel_raw_cpu = p_cpu
        except Exception:
            pass

        if status in ("OFFLINE", "INSTALLING"):
            cpu_display = 0.0
            ark_ram_bytes = 0
            ark_raw_cpu = 0.0
            self._proc_cache.clear()
        else:
            cpu_display = round(ark_cpu_pct, 1)

        app_ram_bytes = panel_ram_bytes + ark_ram_bytes
        app_ram_gb = round(app_ram_bytes / (1024**3), 2)
        panel_ram_gb = round(panel_ram_bytes / (1024**3), 2)
        app_cpu_pct = round(min(100.0, (panel_raw_cpu + ark_raw_cpu) / effective_cores), 1)
        app_ram_pct = round((app_ram_bytes / total_ram_bytes) * 100, 1) if total_ram_bytes > 0 else 0.0

        return {
            "status": status,
            "cpu_percent": cpu_display,
            "ark_cpu_percent": cpu_display,
            "ark_cpu_raw": round(ark_raw_cpu, 1),
            "app_cpu_percent": app_cpu_pct,
            "panel_cpu_percent": round(min(100.0, panel_raw_cpu / effective_cores), 1),
            "host_cpu_percent": round(cpu_pct, 1),
            "num_cores": num_cores,
            "cpu_limit_cores": cpu_limit_cores,
            "ram_total_gb": ram_total_gb,
            "ram_used_gb": ram_used_gb,
            "ram_percent": ram_pct,
            "app_ram_gb": app_ram_gb,
            "app_ram_percent": app_ram_pct,
            "panel_ram_gb": panel_ram_gb,
            "ark_ram_gb": round(ark_ram_bytes / (1024**3), 2),
            "disk_total_gb": disk_total_gb,
            "disk_used_gb": disk_used_gb,
            "disk_percent": disk_pct,
            "app_disk_used_gb": app_disk_used_gb,
            "disk_quota_gb": disk_quota_gb,
            "app_disk_percent": app_disk_pct,
            "limits": {
                "cpu_limit": cpu_limit_cores,
                "mem_limit_gb": ram_total_gb if cgroup_limit else None,
                "disk_quota_gb": disk_quota_gb,
            },
            "uptime_seconds": uptime_seconds,
            "uptime_formatted": self._format_uptime(uptime_seconds)
        }

    def _format_uptime(self, total_seconds: int) -> str:
        if total_seconds <= 0:
            return "Inactivo"
        hours, rem = divmod(total_seconds, 3600)
        minutes, seconds = divmod(rem, 60)
        if hours > 0:
            return f"{hours}h {minutes}m {seconds}s"
        return f"{minutes}m {seconds}s"

    def get_history(self) -> List[Dict[str, Any]]:
        if not self.history:
            cur = self.get_current_metrics()
            return [{
                "timestamp": time.strftime("%H:%M:%S"),
                "cpu_percent": cur["cpu_percent"],
                "ram_used_gb": cur["ram_used_gb"],
                "ram_percent": cur["ram_percent"],
                "ark_ram_gb": cur["ark_ram_gb"]
            }]
        return list(self.history)

metrics_manager = MetricsManager()
