"""Diagnóstico automático de caídas y errores en ``ShooterGame.log`` por instancia ARK.

Características de seguridad y rendimiento:
- Resuelve ``log_file`` exclusivamente mediante ``instance_registry.resolve_paths(instance_id)``.
- Valida con ``Path.resolve()`` que el archivo permanezca estrictamente dentro del
  directorio permitido de la instancia (rechaza path traversal y symlinks).
- Lee únicamente el final acotado del archivo (últimos 128 KB / 200 líneas máximo).
- Nunca expone rutas absolutas del host y redacta posibles contraseñas o tokens.
"""

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    get_current_instance_id,
    validate_instance_id,
)
from app.core.instance_registry import instance_registry

MAX_TAIL_BYTES = 128 * 1024  # 128 KB máximo
MAX_TAIL_LINES = 200
MAX_EXCERPT_LINES = 18

_SENSITIVE_KV_RE = re.compile(
    r"(?i)(\b(?:ServerAdminPassword|ServerPassword|RCONPassword|SpectatorPassword|"
    r"AdminPassword|Password|Token|Secret|ApiKey|API_KEY|AuthToken|WebhookUrl|Webhook)"
    r"\s*[=:]\s*)([^\s?&\"'`<>]+)"
)
_DISCORD_WEBHOOK_RE = re.compile(
    r"https?://(?:(?:ptb|canary)\.)?(?:discord\.com|discordapp\.com)/api/webhooks/[^\s\"'<>]+",
    re.IGNORECASE,
)
_BEARER_TOKEN_RE = re.compile(r"(?i)(\bBearer\s+)[A-Za-z0-9._\-]{8,}")
_MOD_ID_RE = re.compile(
    r"(?i)(?:\bmod[\s_:-]*(?:id)?[\s_:=#-]*|content/mods/|workshop/content/\d+/)(\d{6,12})\b"
)

# Patrones de diagnóstico específicos para ARK: Survival Evolved (ShooterGameServer / Unreal)
_OOM_PATTERN = re.compile(
    r"(?i)(?:out\s+of\s+memory|ran\s+out\s+of\s+memory\s+allocating|"
    r"fmallocbinned|oom[\s_-]*killer|killed\s+process.*shootergameserver|"
    r"cannot\s+allocate\s+memory|std::bad_alloc|virtualalloc.*failed|"
    r"memory\s+allocation\s+failed|exit\s+code\s+(?:137|-9)|sigkill)"
)

_PORT_IN_USE_PATTERN = re.compile(
    r"(?i)(?:address\s+already\s+in\s+use|eaddrinuse|failed\s+to\s+bind|"
    r"bind\s*\(\s*\)\s*failed|could\s+not\s+bind\s+socket|"
    r"unable\s+to\s+bind.*port|steamsocketsopensource.*bind|"
    r"socket\s+bind\s+failed|port\s+\d+.*already\s+in\s+use|"
    r"rcon.*bind.*failed|cannot\s+bind\s+to\s+(?:port|address))"
)

_MOD_ERROR_PATTERN = re.compile(
    r"(?i)(?:unable\s+to\s+load\s+mod|failed\s+to\s+(?:download|install|mount|load)\s+mod|"
    r"corrupt(?:ed)?\s+mod|missing\s+mod|outdated\s+mod|mod\s+version\s+mismatch|"
    r"could\s+not\s+find\s+mod|mod\s+\d+.*(?:corrupt|missing|outdated|mismatch|failed|error)|"
    r"workshop.*(?:failed|error|corrupt|mismatch|timeout)|"
    r"primalgamedata.*(?:mod|missing|failed|corrupt)|"
    r"(?:fatal\s+error|assertion\s+failed|error).*shootergame/content/mods/\d+)"
)

_SAVE_CORRUPTION_PATTERN = re.compile(
    r"(?i)(?:\.ark(?:profile|tribe)?\b.*(?:corrupt|failed\s+to\s+load|invalid|error|truncated)|"
    r"corrupt(?:ed)?\s+(?:save|world|map)|save\s+file.*corrupt|"
    r"(?:failed|unable)\s+to\s+load\s+(?:world|map|save|ark\s+save)|"
    r"error\s+loading\s+(?:world|map|save)|"
    r"farchive.*(?:corrupt|bad\s+name\s+index|eof|serialize)|"
    r"bad\s+name\s+index|archive\s+is\s+corrupted|corrupt\s+data\s+found|"
    r"map\s+file.*(?:missing|corrupt)|failed\s+to\s+open\s+descriptor\s+file|"
    r"cannot\s+open\s+save\s+file)"
)

_UNREAL_CRASH_PATTERN = re.compile(
    r"(?i)(?:assertion\s+failed:|fatal\s+error!|lowlevelfatalerror|"
    r"signal\s+11\s+caught|sigsegv|segmentation\s+fault|"
    r"unhandled\s+exception|ensure\s+condition\s+failed|"
    r"===\s*critical\s+error:\s*===|pure\s+virtual\s+function\s+being\s+called|"
    r"shootergameserver.*(?:crash|aborted|terminated\s+abnormally)|callstack:)"
)


class DiagnosticManager:
    """Analiza de forma segura el tail de ``ShooterGame.log`` de la instancia ARK activa."""

    def __init__(
        self,
        max_tail_bytes: int = MAX_TAIL_BYTES,
        max_tail_lines: int = MAX_TAIL_LINES,
    ) -> None:
        self.max_tail_bytes = max(4096, int(max_tail_bytes))
        self.max_tail_lines = max(20, int(max_tail_lines))

    def _resolve_safe_log_path(
        self,
        instance_id: Optional[str] = None,
    ) -> Tuple[str, Optional[Path], str, bool]:
        """Resuelve y valida ``log_file`` dentro del directorio permitido de la instancia.

        Retorna ``(instance_id, safe_resolved_path_or_None, safe_relative_name, path_safe)``.
        Si el archivo es un symlink o escapa fuera del directorio permitido, retorna
        ``(iid, None, "ShooterGame.log", False)`` sin leer ningún dato.
        """
        raw_id = get_current_instance_id() if instance_id is None else instance_id
        iid = validate_instance_id(raw_id)
        paths = instance_registry.resolve_paths(iid)

        log_path = Path(paths["log_file"])
        saved_root = Path(paths["saved_root"]).resolve()
        allowed_dir = saved_root if iid == DEFAULT_INSTANCE_ID else Path(paths["save_dir"]).resolve()

        # Rechazar symlinks explícitamente tanto en el archivo como en su directorio padre inmediato
        if log_path.is_symlink():
            return iid, None, "ShooterGame.log", False

        try:
            parent_dir = log_path.parent
            while True:
                if parent_dir.is_symlink():
                    return iid, None, "ShooterGame.log", False
                if parent_dir.resolve() == allowed_dir or parent_dir == parent_dir.parent:
                    break
                parent_dir = parent_dir.parent
        except Exception:
            return iid, None, "ShooterGame.log", False

        try:
            resolved_log = log_path.resolve(strict=False)
            resolved_log.relative_to(allowed_dir)
        except (ValueError, OSError):
            return iid, None, "ShooterGame.log", False

        try:
            rel_display = resolved_log.relative_to(saved_root).as_posix()
        except ValueError:
            rel_display = resolved_log.name or "ShooterGame.log"

        return iid, resolved_log, rel_display, True

    def _read_bounded_tail(self, path: Path) -> Tuple[str, int]:
        """Lee únicamente los últimos ``max_tail_bytes`` y ``max_tail_lines`` del log."""
        if not path.exists() or not path.is_file() or path.is_symlink():
            return "", 0

        try:
            file_size = path.stat().st_size
            if file_size <= 0:
                return "", 0
            start = max(0, file_size - self.max_tail_bytes)
            with open(path, "rb") as fh:
                fh.seek(start)
                raw = fh.read(self.max_tail_bytes)
            text = raw.decode("utf-8", errors="replace")
            lines = text.splitlines()
            if start > 0 and len(lines) > 1:
                # Descartar posible primera línea cortada a mitad de byte
                lines = lines[1:]
            tail_lines = lines[-self.max_tail_lines:]
            return "\n".join(tail_lines), len(tail_lines)
        except OSError:
            return "", 0

    def _redact_sensitive(self, text: str) -> str:
        """Redacta contraseñas, tokens y URLs de webhooks que puedan aparecer en el log."""
        if not text:
            return ""
        sanitized = _DISCORD_WEBHOOK_RE.sub("https://discord.com/api/webhooks/[REDACTED]", text)
        sanitized = _SENSITIVE_KV_RE.sub(r"\1********", sanitized)
        sanitized = _BEARER_TOKEN_RE.sub(r"\1********", sanitized)

        secrets_to_mask: List[str] = []
        for attr in ("admin_password", "admin_ark_password", "server_password", "secret_key"):
            val = getattr(settings, attr, None)
            if isinstance(val, str) and len(val) >= 4:
                secrets_to_mask.append(val)

        for secret_val in sorted(set(secrets_to_mask), key=len, reverse=True):
            sanitized = sanitized.replace(secret_val, "********")

        return sanitized

    def _extract_excerpt(self, text: str, pattern: re.Pattern, max_lines: int = MAX_EXCERPT_LINES) -> str:
        """Extrae un bloque acotado alrededor de la última coincidencia relevante."""
        lines = text.splitlines()
        if not lines:
            return ""
        matched_idx: Optional[int] = None
        for idx in range(len(lines) - 1, -1, -1):
            if pattern.search(lines[idx]):
                matched_idx = idx
                break

        if matched_idx is None:
            excerpt = "\n".join(lines[-max_lines:])
        else:
            start = max(0, matched_idx - 3)
            end = min(len(lines), matched_idx + max_lines - 3)
            excerpt = "\n".join(lines[start:end])

        return self._redact_sensitive(excerpt)

    def _build_response(
        self,
        *,
        status: str,
        instance_id: str,
        has_issue: bool,
        category: str,
        severity: str,
        title: str,
        cause: str,
        suggestion: str,
        log_exists: bool,
        log_name: str,
        log_relative_path: str,
        lines_analyzed: int,
        excerpt: str,
        path_safe: bool = True,
    ) -> Dict[str, Any]:
        return {
            "status": status,
            "instance_id": instance_id,
            "has_issue": has_issue,
            "category": category,
            "severity": severity,
            "title": title,
            "cause": cause,
            "suggestion": suggestion,
            "recommendation": suggestion,
            "log_exists": log_exists,
            "log_name": log_name,
            "log_relative_path": log_relative_path,
            "lines_analyzed": lines_analyzed,
            "excerpt": excerpt,
            "path_safe": path_safe,
            "analyzed_at": time.time(),
        }

    def analyze_latest(
        self,
        instance_id: Optional[str] = None,
        *,
        exit_code: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Inspecciona el tail de ``ShooterGame.log`` de la instancia y clasifica causas de crash."""
        iid, resolved_log, rel_path, path_safe = self._resolve_safe_log_path(instance_id)

        if not path_safe or resolved_log is None:
            return self._build_response(
                status="invalid_path",
                instance_id=iid,
                has_issue=False,
                category="invalid_path",
                severity="warning",
                title="Ruta de registro rechazada por seguridad",
                cause="La ruta de ShooterGame.log apunta fuera del directorio permitido de la instancia o usa un enlace simbólico no permitido.",
                suggestion="Verifica que ShooterGame/Saved/Logs/ShooterGame.log sea un archivo regular dentro del directorio de datos de la instancia.",
                log_exists=False,
                log_name="ShooterGame.log",
                log_relative_path="ShooterGame.log",
                lines_analyzed=0,
                excerpt="",
                path_safe=False,
            )

        log_name = resolved_log.name or "ShooterGame.log"
        if not resolved_log.exists() or not resolved_log.is_file():
            if exit_code in (-9, 137):
                return self._build_response(
                    status="issue_detected",
                    instance_id=iid,
                    has_issue=True,
                    category="oom",
                    severity="critical",
                    title="Falta de Memoria RAM / Terminación por OOM (SIGKILL)",
                    cause=f"El proceso finalizó abruptamente con código {exit_code} antes de escribir en ShooterGame.log, síntoma típico del OOM Killer de Linux/Docker.",
                    suggestion="Incrementa la memoria RAM asignada al contenedor en docker-compose.yml o reduce la carga de mods y dinosaurios activos.",
                    log_exists=False,
                    log_name=log_name,
                    log_relative_path=rel_path,
                    lines_analyzed=0,
                    excerpt=f"Process terminated with exit code {exit_code} (SIGKILL).",
                )
            return self._build_response(
                status="no_log",
                instance_id=iid,
                has_issue=False,
                category="no_log",
                severity="info",
                title="Aún no existe ShooterGame.log",
                cause="El servidor todavía no ha generado el archivo ShooterGame.log para esta instancia o nunca se ha iniciado.",
                suggestion="Inicia el servidor al menos una vez para generar registros de diagnóstico.",
                log_exists=False,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=0,
                excerpt="",
            )

        tail_text, lines_count = self._read_bounded_tail(resolved_log)
        if not tail_text.strip():
            return self._build_response(
                status="ok",
                instance_id=iid,
                has_issue=False,
                category="healthy",
                severity="ok",
                title="Registro vacío sin errores",
                cause="ShooterGame.log existe pero no contiene entradas recientes todavía.",
                suggestion="Espera a que el servidor escriba actividad en el registro o vuelve a ejecutar el diagnóstico tras el arranque.",
                log_exists=True,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=0,
                excerpt="",
            )

        # 1. Falta de memoria (OOM)
        if _OOM_PATTERN.search(tail_text) or exit_code in (-9, 137):
            return self._build_response(
                status="issue_detected",
                instance_id=iid,
                has_issue=True,
                category="oom",
                severity="critical",
                title="Falta de Memoria RAM (OOM / Memoria agotada)",
                cause="El proceso ShooterGameServer agotó la memoria RAM disponible y fue terminado por el asignador de Unreal o el OOM Killer del sistema.",
                suggestion="Asigna más RAM al contenedor (recomendado >= 8 GB por mapa en ARK), revisa el Watchdog anti-OOM en Tareas y reduce mods pesados.",
                log_exists=True,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=lines_count,
                excerpt=self._extract_excerpt(tail_text, _OOM_PATTERN),
            )

        # 2. Puerto ocupado / fallo de bind
        if _PORT_IN_USE_PATTERN.search(tail_text):
            return self._build_response(
                status="issue_detected",
                instance_id=iid,
                has_issue=True,
                category="port_in_use",
                severity="critical",
                title="Puerto de red ocupado (Error de bind)",
                cause="El puerto de juego (UDP), Steam Query o RCON ya está siendo utilizado por otro proceso o por otro nodo del clúster.",
                suggestion="Verifica en la pestaña Clúster / Ajustes que los puertos Game, Query y RCON no se solapen con otro servidor o contenedor activo.",
                log_exists=True,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=lines_count,
                excerpt=self._extract_excerpt(tail_text, _PORT_IN_USE_PATTERN),
            )

        # 3. Mod corrupto, faltante o desactualizado
        if _MOD_ERROR_PATTERN.search(tail_text):
            mod_match = _MOD_ID_RE.search(tail_text)
            mod_hint = f" (Mod ID: {mod_match.group(1)})" if mod_match else ""
            return self._build_response(
                status="issue_detected",
                instance_id=iid,
                has_issue=True,
                category="mod_error",
                severity="critical",
                title=f"Mod corrupto, faltante o desactualizado{mod_hint}",
                cause=f"ARK no pudo descargar, montar o validar correctamente uno de los mods de Steam Workshop{mod_hint}.",
                suggestion="Abre la pestaña Mods, ejecuta 'Actualizar Mods' o retira temporalmente el mod problemático y verifica la integridad de Steam Workshop.",
                log_exists=True,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=lines_count,
                excerpt=self._extract_excerpt(tail_text, _MOD_ERROR_PATTERN),
            )

        # 4. Corrupción de mapa o archivo save (.ark / .arkprofile / .arktribe)
        if _SAVE_CORRUPTION_PATTERN.search(tail_text):
            return self._build_response(
                status="issue_detected",
                instance_id=iid,
                has_issue=True,
                category="save_corruption",
                severity="critical",
                title="Corrupción de mapa o archivo de guardado (.ark)",
                cause="Unreal Engine detectó un archivo de mundo (.ark), perfil (.arkprofile) o tribu (.arktribe) dañado o truncado al cargar.",
                suggestion="Detén el servidor y restaura la copia de seguridad más reciente desde la pestaña Respaldos (o un archivo .ark anterior en SavedArks).",
                log_exists=True,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=lines_count,
                excerpt=self._extract_excerpt(tail_text, _SAVE_CORRUPTION_PATTERN),
            )

        # 5. Crash genérico de Unreal Engine / ShooterGameServer
        if _UNREAL_CRASH_PATTERN.search(tail_text):
            return self._build_response(
                status="issue_detected",
                instance_id=iid,
                has_issue=True,
                category="unreal_crash",
                severity="critical",
                title="Crash interno de Unreal Engine / ShooterGameServer",
                cause="El motor de ARK registró un error fatal (Assertion failed / LowLevelFatalError / SIGSEGV) que cerró el servidor inesperadamente.",
                suggestion="Revisa el extracto del log, verifica mods recientes y valida los archivos del servidor con SteamCMD si el fallo persiste.",
                log_exists=True,
                log_name=log_name,
                log_relative_path=rel_path,
                lines_analyzed=lines_count,
                excerpt=self._extract_excerpt(tail_text, _UNREAL_CRASH_PATTERN),
            )

        # 6. Log sano sin patrones de crash
        recent_excerpt = self._redact_sensitive(
            "\n".join(tail_text.splitlines()[-min(10, MAX_EXCERPT_LINES):])
        )
        return self._build_response(
            status="ok",
            instance_id=iid,
            has_issue=False,
            category="healthy",
            severity="ok",
            title="Sin patrones de crash detectados",
            cause="El tramo reciente de ShooterGame.log no muestra errores de memoria, puertos, mods ni fallos fatales de Unreal Engine.",
            suggestion="El registro parece saludable. Si experimentas problemas, descarga el log completo para una inspección detallada.",
            log_exists=True,
            log_name=log_name,
            log_relative_path=rel_path,
            lines_analyzed=lines_count,
            excerpt=recent_excerpt,
        )


diagnostic_manager = DiagnosticManager()
