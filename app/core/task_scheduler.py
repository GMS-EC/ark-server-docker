import os
import time
import asyncio
import logging
from datetime import datetime
from typing import Optional, Dict, Any, Tuple
from pathlib import Path

from app.config import settings
from app.core.process_manager import process_manager
from app.core.backup_manager import backup_manager
from app.core.webhook_manager import webhook_manager
from app.core.metrics_manager import metrics_manager

logger = logging.getLogger("arkserver.tasks")


class TaskScheduler:
    """
    Planificador de tareas y automatizaciones para ARK con paridad total con ark-server-docker:
    - Control de Horario de Encendido/Apagado (Power Schedule) respetando jugadores activos y avisos in-game.
    - Reinicio automático periódico cada X horas (AUTO_RESTART_HOURS) con cuenta regresiva.
    - Copias de seguridad automáticas con rotación (BACKUP_INTERVAL_HOURS).
    - Repoblación periódica de dinosaurios salvajes (Dino Wipe).
    - Limpieza automática de logs antiguos y crash dumps (>7 días).
    """
    def __init__(self):
        self._running = False
        self._loop_task: Optional[asyncio.Task] = None
        self._last_backup_time = time.time()
        self._last_dino_wipe_time = time.time()
        self._last_restart_time = time.time()
        self._last_cleanup_time = time.time()
        self._schedule_warn_sent = False
        self._postponed_player_count: Optional[int] = None
        self._last_schedule_minute: Optional[Tuple[int, int, int, int, int]] = None

        # Estado en tiempo real para el panel (últimas ejecuciones reales)
        self._started_at: Optional[float] = None
        self._ticks: int = 0
        self._errors: int = 0
        self._restart_in_progress: bool = False
        self.last_backup_ts: Optional[float] = None
        self.last_dino_wipe_ts: Optional[float] = None
        self.last_restart_ts: Optional[float] = None
        self.last_cleanup_ts: Optional[float] = None
        self.last_power_event_ts: Optional[float] = None
        self.last_power_event: Optional[str] = None
        self._last_error: Optional[str] = None
        self._high_ram_strikes: int = 0
        self._last_ram_guard_time: float = 0.0
        self.last_ram_guard_ts: Optional[float] = None
        self.last_ram_guard_event: Optional[str] = None

    def _get_ram_guard_config(self, cfg: Dict[str, Any]) -> Tuple[bool, int]:
        env_default = os.getenv("AUTO_RAM_RESTART_ENABLED", "true").lower() in ("true", "1", "yes")
        raw_enabled = cfg.get("auto_ram_restart_enabled", env_default)
        enabled = raw_enabled if isinstance(raw_enabled, bool) else str(raw_enabled).lower() in ("true", "1", "yes")
        try:
            threshold = max(70, min(98, int(cfg.get("auto_ram_threshold_pct", os.getenv("AUTO_RAM_THRESHOLD_PCT", 90)))))
        except Exception:
            threshold = 90
        return enabled, threshold

    def _fmt_ts(self, ts: Optional[float]) -> Optional[str]:
        if not ts:
            return None
        return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M:%S")

    def get_status(self) -> Dict[str, Any]:
        """Devuelve el estado del planificador para mostrarlo en el panel."""
        now = time.time()
        cfg = settings.runtime_config
        schedule_enabled = str(cfg.get("schedule_enabled", os.getenv("SCHEDULE_ENABLED", "false"))).lower() in ("true", "1", "yes")
        backup_enabled = bool(cfg.get("auto_backup_enabled", True)) and os.getenv("BACKUP_ENABLED", "true").lower() in ("true", "1", "yes")
        backup_interval = int(cfg.get("auto_backup_interval_hours", os.getenv("BACKUP_INTERVAL_HOURS", 6)))
        dino_wipe_enabled = bool(cfg.get("auto_dino_wipe_enabled", False))
        wipe_interval = int(cfg.get("auto_dino_wipe_hours", 24))
        restart_hours = int(cfg.get("auto_restart_hours", os.getenv("AUTO_RESTART_HOURS", 0)))
        ram_guard_enabled, ram_threshold_pct = self._get_ram_guard_config(cfg)

        def next_in(interval_hours: int, last: float) -> Optional[int]:
            if interval_hours <= 0:
                return None
            interval = interval_hours * 3600
            return max(0, int(last + interval - now))

        return {
            "running": self._running,
            "started_at": self._fmt_ts(self._started_at),
            "ticks": self._ticks,
            "errors": self._errors,
            "last_error": self._last_error,
            "config": {
                "schedule_enabled": schedule_enabled,
                "backup_enabled": backup_enabled,
                "auto_backup_enabled": backup_enabled,
                "auto_backup_interval_hours": backup_interval,
                "backup_max_count": int(cfg.get("backup_max_count", os.getenv("BACKUP_MAX_COUNT", 10))),
                "auto_dino_wipe_enabled": dino_wipe_enabled,
                "auto_dino_wipe_hours": wipe_interval,
                "auto_restart_hours": restart_hours,
                "auto_ram_restart_enabled": ram_guard_enabled,
                "auto_ram_threshold_pct": ram_threshold_pct,
            },
            "schedule": {
                "start": cfg.get("schedule_start", os.getenv("SCHEDULE_START", "20:00")),
                "stop": cfg.get("schedule_stop", os.getenv("SCHEDULE_STOP", "00:00")),
                "warn_mins": int(cfg.get("schedule_warn_mins", cfg.get("schedule_warn_minutes", os.getenv("SCHEDULE_WARN_MINUTES", 10)))),
                "warn_sent": self._schedule_warn_sent,
                "last_event": self.last_power_event,
                "last_event_at": self._fmt_ts(self.last_power_event_ts),
            },
            "last_backup": self._fmt_ts(self.last_backup_ts),
            "next_backup_seconds": next_in(backup_interval, self._last_backup_time) if backup_enabled else None,
            "last_dino_wipe": self._fmt_ts(self.last_dino_wipe_ts),
            "next_dino_wipe_seconds": next_in(wipe_interval, self._last_dino_wipe_time) if dino_wipe_enabled else None,
            "last_restart": self._fmt_ts(self.last_restart_ts),
            "next_restart_seconds": next_in(restart_hours, self._last_restart_time) if restart_hours > 0 else None,
            "last_cleanup": self._fmt_ts(self.last_cleanup_ts),
            "last_ram_guard": self._fmt_ts(self.last_ram_guard_ts),
            "last_ram_guard_event": self.last_ram_guard_event,
            "high_ram_strikes": self._high_ram_strikes,
        }

    def start_loop(self):
        if not self._running:
            self._running = True
            self._started_at = time.time()
            self._loop_task = asyncio.create_task(self._scheduler_loop())

    def stop_loop(self):
        self._running = False
        if self._loop_task:
            self._loop_task.cancel()

    async def _scheduler_loop(self):
        while self._running:
            try:
                now = time.time()
                now_dt = datetime.now()
                cur_minute = (now_dt.year, now_dt.month, now_dt.day, now_dt.hour, now_dt.minute)
                self._ticks += 1
                cfg = settings.runtime_config

                # 1. Horario de Encendido / Apagado (alineado por minuto calendario)
                if cur_minute != self._last_schedule_minute:
                    self._last_schedule_minute = cur_minute
                    await self._check_power_schedule(now_dt=now_dt)

                # 2. Copia de seguridad automática
                backup_enabled = bool(cfg.get("auto_backup_enabled", True)) and os.getenv("BACKUP_ENABLED", "true").lower() in ("true", "1", "yes")
                if backup_enabled:
                    interval_sec = int(cfg.get("auto_backup_interval_hours", os.getenv("BACKUP_INTERVAL_HOURS", 6))) * 3600
                    if interval_sec > 0 and now - self._last_backup_time >= interval_sec:
                        self._last_backup_time = now
                        logger.info("Ejecutando copia de seguridad programada...")
                        res = await backup_manager.create_backup("auto")
                        if res.get("success"):
                            self.last_backup_ts = time.time()
                            logger.info("Copia de seguridad automática completada: %s", res.get("filename"))

                # 3. Dino Wipe automático
                if cfg.get("auto_dino_wipe_enabled", False):
                    wipe_interval_sec = int(cfg.get("auto_dino_wipe_hours", 24)) * 3600
                    if wipe_interval_sec > 0 and now - self._last_dino_wipe_time >= wipe_interval_sec:
                        self._last_dino_wipe_time = now
                        if process_manager.get_status() == "RUNNING":
                            logger.info("Ejecutando Dino Wipe programado...")
                            await process_manager.broadcast_log("[ARK Server Manager] Tarea automática: Ejecutando DestroyWildDinos...")
                            await process_manager.rcon.wipe_wild_dinos()
                            await webhook_manager.notify_dino_wipe()
                            self.last_dino_wipe_ts = time.time()
                            logger.info("Dino Wipe automático ejecutado correctamente.")

                # 4. Reinicio automático periódico (AUTO_RESTART_HOURS)
                restart_hours = int(cfg.get("auto_restart_hours", os.getenv("AUTO_RESTART_HOURS", 0)))
                if restart_hours > 0:
                    restart_interval_sec = restart_hours * 3600
                    if now - self._last_restart_time >= restart_interval_sec:
                        self._last_restart_time = now
                        if process_manager.get_status() == "RUNNING":
                            logger.info(f"Iniciando reinicio automático periódico (cada {restart_hours}h)...")
                            await webhook_manager.notify_restart(restart_hours)
                            asyncio.create_task(self.trigger_safe_restart(countdown_minutes=5))

                # 5. Limpieza periódica de logs antiguos y crash dumps (>7 días)
                if now - self._last_cleanup_time >= 86400:
                    self._last_cleanup_time = now
                    await asyncio.to_thread(self._cleanup_old_logs)
                    self.last_cleanup_ts = time.time()
                    logger.info("Limpieza de logs antiguos y crash dumps finalizada.")

                # 6. Watchdog Anti-OOM por fuga de memoria sostenida
                await self._check_memory_pressure()

            except Exception as e:
                self._errors += 1
                self._last_error = str(e)
                logger.error(f"Error en bucle de tareas: {e}")

            await asyncio.sleep(15)

    async def _check_memory_pressure(self) -> None:
        """Detecta presión sostenida de RAM y ejecuta SaveWorld + reinicio preventivo antes de un OOM Kill."""
        enabled, threshold = self._get_ram_guard_config(settings.runtime_config)
        if not enabled or process_manager.get_status() != "RUNNING" or self._restart_in_progress:
            self._high_ram_strikes = 0
            return

        if self._last_ram_guard_time > 0 and (time.time() - self._last_ram_guard_time) < 600:
            return

        metrics = await metrics_manager.get_current_metrics_async()
        effective_pct = max(
            float(metrics.get("ram_percent", 0.0) or 0.0),
            float(metrics.get("ark_ram_percent", 0.0) or 0.0),
        )
        if effective_pct < threshold:
            self._high_ram_strikes = 0
            return

        self._high_ram_strikes += 1
        if self._high_ram_strikes < 3:
            return

        self._high_ram_strikes = 0
        now = time.time()
        self._last_ram_guard_time = now
        self.last_ram_guard_ts = now

        try:
            await process_manager.rcon.save_world()
        except Exception:
            pass

        try:
            players = await process_manager.rcon.list_players()
        except Exception:
            players = []

        if len(players) == 0:
            await process_manager.broadcast_log(
                f"[Memoria] Uso crítico de RAM sostenido ({effective_pct:.1f}% >= {threshold}%). Mundo guardado; ejecutando reinicio preventivo inmediato (0 jugadores online)..."
            )
            self.last_ram_guard_event = f"reinicio inmediato ({effective_pct:.1f}%)"
            await webhook_manager.notify_memory_guard(effective_pct, threshold, immediate=True)
            await process_manager.restart_server()
            self.last_restart_ts = time.time()
        else:
            await process_manager.broadcast_log(
                f"[Memoria] Uso crítico de RAM sostenido ({effective_pct:.1f}% >= {threshold}%). Mundo guardado; iniciando reinicio preventivo en 2 min ({len(players)} online)..."
            )
            self.last_ram_guard_event = f"reinicio 2m ({effective_pct:.1f}%)"
            await webhook_manager.notify_memory_guard(effective_pct, threshold, immediate=False)
            asyncio.create_task(self.trigger_safe_restart(countdown_minutes=2))

    async def _check_power_schedule(self, now_dt: Optional[datetime] = None):
        """Monitorea la ventana de horario de juego configurada."""
        cfg = settings.runtime_config
        schedule_enabled = str(cfg.get("schedule_enabled", os.getenv("SCHEDULE_ENABLED", "false"))).lower() in ("true", "1", "yes")
        if not schedule_enabled:
            return

        start_str = cfg.get("schedule_start", os.getenv("SCHEDULE_START", "20:00"))
        stop_str = cfg.get("schedule_stop", os.getenv("SCHEDULE_STOP", "00:00"))
        warn_mins = int(cfg.get("schedule_warn_mins", cfg.get("schedule_warn_minutes", os.getenv("SCHEDULE_WARN_MINUTES", 10))))

        try:
            now_dt = now_dt or datetime.now()
            now_minutes = now_dt.hour * 60 + now_dt.minute

            s_h, s_m = map(int, start_str.split(":"))
            start_minutes = s_h * 60 + s_m

            e_h, e_m = map(int, stop_str.split(":"))
            stop_minutes = e_h * 60 + e_m

            if start_minutes <= stop_minutes:
                in_window = start_minutes <= now_minutes < stop_minutes
                mins_until_stop = stop_minutes - now_minutes
            else:
                in_window = (now_minutes >= start_minutes) or (now_minutes < stop_minutes)
                if now_minutes >= start_minutes:
                    mins_until_stop = 1440 - now_minutes + stop_minutes
                else:
                    mins_until_stop = stop_minutes - now_minutes

            server_status = process_manager.get_status()

            # Caso A: Dentro de la ventana activa -> autoencender si está apagado o enviar aviso previo antes del corte
            if in_window:
                self._postponed_player_count = None
                if server_status == "OFFLINE" and process_manager.is_installed():
                    self._schedule_warn_sent = False
                    await process_manager.broadcast_log(f"[Horario] Dentro de horario activo ({start_str} - {stop_str}). Encendiendo servidor...")
                    await webhook_manager.notify_starting()
                    await process_manager.start_server()
                    self.last_power_event = f"autoencendido ({start_str})"
                    self.last_power_event_ts = time.time()
                elif server_status == "RUNNING":
                    if 0 < mins_until_stop <= warn_mins:
                        if not self._schedule_warn_sent:
                            warn_msg = f"[HORARIO] El horario activo finaliza en {mins_until_stop} min. El servidor se apagara en {stop_str}."
                            await process_manager.broadcast_log(f"[Horario] {warn_msg}")
                            await process_manager.rcon.broadcast(warn_msg)
                            await webhook_manager.notify_shutdown_warn(mins_until_stop)
                            self._schedule_warn_sent = True
                            self.last_power_event = f"aviso apagado en {mins_until_stop} min"
                            self.last_power_event_ts = time.time()
                    else:
                        self._schedule_warn_sent = False

            # Caso B: Fuera de la ventana activa con el servidor corriendo -> verificar jugadores y apagar
            elif server_status == "RUNNING":
                players = await process_manager.rcon.list_players()
                player_count = len(players)
                if player_count > 0:
                    if self._postponed_player_count != player_count:
                        self._postponed_player_count = player_count
                        await process_manager.broadcast_log(
                            f"[Horario] Hora de apagado ({stop_str}) alcanzada pero hay {player_count} superviviente(s) conectado(s). Posponiendo apagado hasta que se desconecten..."
                        )
                        self.last_power_event = f"pospuesto ({player_count} online)"
                        self.last_power_event_ts = time.time()
                else:
                    await process_manager.broadcast_log(f"[Horario] Hora de apagado ({stop_str}) alcanzada y 0 jugadores. Deteniendo servidor...")
                    await webhook_manager.send_discord_embed("SHUTDOWN")
                    await process_manager.stop_server()
                    self._schedule_warn_sent = False
                    self._postponed_player_count = None
                    self.last_power_event = f"apagado ({stop_str})"
                    self.last_power_event_ts = time.time()

        except Exception as e:
            logger.debug(f"Error evaluando horario programado: {e}")

    def _cleanup_old_logs(self):
        """Purga crash dumps (.dmp) y logs antiguos de más de 7 días."""
        cutoff = time.time() - (7 * 86400)
        logs_dirs = [
            settings.ark_data_dir / "ShooterGame" / "Saved" / "Logs",
            Path("/var/log/arktools")
        ]
        for ldir in logs_dirs:
            if ldir.exists() and ldir.is_dir():
                try:
                    for item in ldir.iterdir():
                        if item.is_file() and not item.is_symlink() and item.stat().st_mtime < cutoff:
                            if item.suffix in (".dmp", ".log", ".crashdump"):
                                item.unlink()
                except Exception:
                    pass

    async def trigger_safe_restart(self, countdown_minutes: int = 5):
        """Inicia un reinicio seguro con avisos in-game y guardado de mundo."""
        if self._restart_in_progress:
            return
        self._restart_in_progress = True
        try:
            await self._run_safe_restart(countdown_minutes)
        finally:
            self._restart_in_progress = False

    async def _run_safe_restart(self, countdown_minutes: int):
        if process_manager.get_status() != "RUNNING":
            return

        minutes_left = countdown_minutes
        while minutes_left > 0:
            msg = f"ATENCION: El servidor se reiniciara en {minutes_left} minuto{'s' if minutes_left > 1 else ''}."
            await process_manager.broadcast_log(f"[ARK Server Manager] {msg}")
            await process_manager.rcon.broadcast(msg)

            if minutes_left > 1:
                await asyncio.sleep(60)
                minutes_left -= 1
            else:
                await asyncio.sleep(50)
                await process_manager.rcon.broadcast("El servidor se reinicia en 10 segundos! Guardando...")
                await asyncio.sleep(10)
                minutes_left = 0

        await process_manager.restart_server()
        self.last_restart_ts = time.time()


task_scheduler = TaskScheduler()
