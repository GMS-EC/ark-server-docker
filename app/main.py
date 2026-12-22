import time
import json
import shutil
import os
import asyncio
from http.cookies import SimpleCookie
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Dict, Any, Optional, List
from urllib.parse import parse_qs

from fastapi import (
    FastAPI, WebSocket, WebSocketDisconnect, Depends,
    HTTPException, Request, Response, Form, status,
    Query
)
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.gzip import GZipMiddleware
from pydantic import BaseModel

from app.config import settings, BASE_DIR, get_app_version
from app.core.security import (
    create_session_token, verify_admin_credentials, is_authenticated,
    require_auth, check_login_rate_limit, record_failed_login, reset_failed_login,
    revoke_session_token, get_trusted_client_ip, is_https_request, SESSION_COOKIE_NAME
)
from app.core.instance_context import (
    DEFAULT_INSTANCE_ID,
    get_current_instance_id,
    sanitize_instance_id,
    set_current_instance_id,
    reset_current_instance_id,
)
from app.core.instance_registry import instance_registry
from app.core.process_manager import process_manager
from app.core.diagnostic_manager import diagnostic_manager
from app.core.player_manager import player_manager
from app.core.metrics_manager import metrics_manager
from app.core.ark_settings_manager import ark_settings_manager
from app.core.task_scheduler import task_scheduler
from app.core.webhook_manager import webhook_manager
from app.core.activity_manager import activity_manager
from app.core.cluster_manager import cluster_manager
from app.core.database import db
from app.core.mfa import create_mfa_challenge_token
from app.core.rbac_manager import rbac_manager
from app.routers import account as account_router
from app.routers import activity as activity_router
from app.routers import backups as backups_router
from app.routers import cluster as cluster_router
from app.routers import files as files_router
from app.routers import notifications as notifications_router
from app.routers import settings as settings_router
from app.routers import tasks as tasks_router
from app.routers import users as users_router
from app.routers.cluster import system_router as cluster_system_router


class InstanceContextMiddleware:
    """Middleware ASGI puro para aislar ``instance_id`` en peticiones HTTP y WebSocket.

    Orden de resolución:
    1. Cabecera ``X-Ark-Instance``
    2. Query param ``?instance=``
    3. Cookie ``ark_instance``
    4. Fallback seguro ``"main"`` (también ante valores inválidos para no romper UI/WebSocket)
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _parse_ark_instance_cookie(cookie_header: str) -> Optional[str]:
        if not cookie_header:
            return None
        cookies = SimpleCookie()
        try:
            cookies.load(cookie_header)
            morsel = cookies.get("ark_instance")
            if morsel and morsel.value.strip():
                return morsel.value.strip()
        except Exception:
            pass
        for part in cookie_header.split(";"):
            if "=" not in part:
                continue
            name, val = part.split("=", 1)
            if name.strip() == "ark_instance" and val.strip():
                return val.strip()
        return None

    @classmethod
    def _extract_raw_instance_id(cls, scope: Dict[str, Any]) -> Optional[str]:
        headers_raw = scope.get("headers") or ()
        cookie_parts: List[str] = []
        for key_bytes, val_bytes in headers_raw:
            key = key_bytes.decode("latin-1").lower()
            if key == "x-ark-instance":
                val = val_bytes.decode("latin-1").strip()
                if val:
                    return val
            elif key == "cookie":
                cval = val_bytes.decode("latin-1").strip()
                if cval:
                    cookie_parts.append(cval)

        query_bytes = scope.get("query_string") or b""
        if query_bytes:
            parsed_qs = parse_qs(query_bytes.decode("latin-1"), keep_blank_values=False)
            instance_vals = parsed_qs.get("instance")
            if instance_vals and instance_vals[0].strip():
                return instance_vals[0].strip()

        if cookie_parts:
            return cls._parse_ark_instance_cookie("; ".join(cookie_parts))

        return None

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        raw_instance = self._extract_raw_instance_id(scope)
        instance_id = sanitize_instance_id(raw_instance, default=DEFAULT_INSTANCE_ID)
        token = set_current_instance_id(instance_id)
        try:
            await self.app(scope, receive, send)
        finally:
            reset_current_instance_id(token)


class AppTrafficMiddleware:
    """Middleware ASGI ligero para contabilizar bytes HTTP y WebSocket propios del panel.

    Solo actualiza dos enteros en memoria bajo lock (sin tocar SQLite ni el sistema de archivos).
    """

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _estimate_request_head_bytes(scope: Dict[str, Any]) -> int:
        total = len(str(scope.get("method") or "GET")) + len(str(scope.get("path") or "/")) + 12
        qs = scope.get("query_string") or b""
        if qs:
            total += len(qs) + 1
        for k, v in scope.get("headers") or ():
            total += len(k) + len(v) + 4
        return total

    @staticmethod
    def _estimate_response_head_bytes(message: Dict[str, Any]) -> int:
        total = 17  # "HTTP/1.1 200 OK\r\n"
        for k, v in message.get("headers") or ():
            total += len(k) + len(v) + 4
        return total

    async def __call__(self, scope, receive, send):
        scope_type = scope.get("type")
        if scope_type == "http":
            rx_acc = self._estimate_request_head_bytes(scope)
            tx_acc = 0

            async def counting_receive():
                nonlocal rx_acc
                message = await receive()
                if message.get("type") == "http.request":
                    body = message.get("body")
                    if body:
                        rx_acc += len(body)
                return message

            async def counting_send(message):
                nonlocal tx_acc
                mtype = message.get("type")
                if mtype == "http.response.start":
                    tx_acc += self._estimate_response_head_bytes(message)
                elif mtype == "http.response.body":
                    body = message.get("body")
                    if body:
                        tx_acc += len(body)
                await send(message)

            try:
                await self.app(scope, counting_receive, counting_send)
            finally:
                metrics_manager.record_app_traffic(rx_bytes=rx_acc, tx_bytes=tx_acc)
            return

        if scope_type == "websocket":
            metrics_manager.record_app_traffic(
                rx_bytes=self._estimate_request_head_bytes(scope),
                tx_bytes=0,
            )

            async def ws_receive():
                message = await receive()
                if message.get("type") == "websocket.receive":
                    raw_bytes = message.get("bytes")
                    if raw_bytes is not None:
                        metrics_manager.record_app_traffic(rx_bytes=len(raw_bytes))
                    else:
                        text = message.get("text")
                        if text:
                            metrics_manager.record_app_traffic(rx_bytes=len(text.encode("utf-8")))
                return message

            async def ws_send(message):
                if message.get("type") == "websocket.send":
                    raw_bytes = message.get("bytes")
                    if raw_bytes is not None:
                        metrics_manager.record_app_traffic(tx_bytes=len(raw_bytes))
                    else:
                        text = message.get("text")
                        if text:
                            metrics_manager.record_app_traffic(tx_bytes=len(text.encode("utf-8")))
                await send(message)

            await self.app(scope, ws_receive, ws_send)
            return

        await self.app(scope, receive, send)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com data:; "
            "img-src 'self' data: https:; "
            "connect-src 'self' ws: wss:; "
            "frame-ancestors 'none'; "
            "base-uri 'self'"
        )
        if is_https_request(request):
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache, must-revalidate"
        return response


class RbacMiddleware:
    """Middleware ASGI puro de autorización RBAC con política default-deny para `/api/*`.

    Se registra ANTES que `InstanceContextMiddleware` (Starlette aplica middlewares en LIFO),
    garantizando que `get_current_instance_id()` ya esté resuelto cuando este middleware evalúa
    el acceso por instancia y los permisos efectivos.
    """

    PUBLIC_PATHS = frozenset({
        "/health",
        "/login",
        "/logout",
        "/manifest.json",
        "/sw.js",
        "/api/auth/login/2fa",
        "/api/auth/passkeys/login/options",
        "/api/auth/passkeys/login/verify",
    })
    AUTH_ONLY_API_GET_PATHS = frozenset({
        "/api/auth/me",
        "/api/auth/sessions",
        "/api/auth/2fa/status",
        "/api/auth/passkeys",
        "/api/permissions",
        "/api/cluster/instances",
        "/api/cluster/status",
    })
    POWER_SERVER_POST_PATHS = frozenset({
        "/api/server/start",
        "/api/server/stop",
        "/api/server/restart",
        "/api/server/restart_safe",
        "/api/server/saveworld",
        "/api/server/save",
        "/api/server/dinowipe",
        "/api/server/dino-wipe",
        "/api/server/broadcast",
    })
    LOGS_GET_PATHS = frozenset({
        "/api/activity",
        "/api/activity/download",
        "/api/server/logs/download",
        "/api/diagnostics/latest",
        "/api/server/alerts",
    })

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _extract_session_token(scope: Dict[str, Any]) -> Optional[str]:
        headers_raw = scope.get("headers") or ()
        cookie_parts: List[str] = []
        bearer_token: Optional[str] = None

        for key_bytes, val_bytes in headers_raw:
            key = key_bytes.decode("latin-1").lower()
            if key == "cookie":
                cval = val_bytes.decode("latin-1").strip()
                if cval:
                    cookie_parts.append(cval)
            elif key == "authorization":
                aval = val_bytes.decode("latin-1").strip()
                if aval.startswith("Bearer "):
                    bearer_token = aval.split(" ", 1)[1].strip()

        if cookie_parts:
            cookie_header = "; ".join(cookie_parts)
            cookies = SimpleCookie()
            try:
                cookies.load(cookie_header)
                morsel = cookies.get(SESSION_COOKIE_NAME)
                if morsel and morsel.value.strip():
                    return morsel.value.strip()
            except Exception:
                pass
            for part in cookie_header.split(";"):
                if "=" not in part:
                    continue
                name, val = part.split("=", 1)
                if name.strip() == SESSION_COOKIE_NAME and val.strip():
                    return val.strip()

        return bearer_token or None

    @classmethod
    def _resolve_api_policy(
        cls,
        method: str,
        norm_path: str,
        active_instance_id: str,
    ):
        """Resuelve `(mode, required_perms, target_instance_id)` para una ruta `/api/*`.

        Modos posibles:
        - `"auth_only"`: cualquier usuario activo autenticado.
        - `"instance_access"`: usuario activo con acceso a `target_instance_id`.
        - `"self_or_perm"`: el propio usuario o permiso `users.manage`.
        - `"any_perm"`: usuario con al menos uno de `required_perms` en `target_instance_id`.
        - `"deny"`: denegación por defecto (default-deny) salvo `owner`.
        """
        # 1. Solo autenticación (sin restricción por instancia activa)
        if method == "GET" and norm_path in cls.AUTH_ONLY_API_GET_PATHS:
            return ("auth_only", (), active_instance_id)

        if (
            (method == "PUT" and norm_path == "/api/auth/me")
            or (method == "POST" and norm_path in (
                "/api/auth/sessions/revoke-others",
                "/api/auth/sessions/clear-revoked",
                "/api/auth/2fa/setup",
                "/api/auth/2fa/confirm",
                "/api/auth/2fa/disable",
                "/api/auth/passkeys/register/options",
                "/api/auth/passkeys/register/verify",
            ))
            or (method == "DELETE" and (
                norm_path.startswith("/api/auth/sessions/")
                or norm_path.startswith("/api/auth/passkeys/")
            ))
        ):
            return ("auth_only", (), active_instance_id)

        # 2. Solo autenticación + acceso a la instancia activa
        if method == "GET" and (
            norm_path == "/api/status"
            or norm_path == "/api/metrics"
            or norm_path.startswith("/api/metrics/")
        ):
            return ("instance_access", (), active_instance_id)

        # 3. Respaldo de base de datos SQLite (`system.backup`)
        if method == "GET" and norm_path in ("/api/cluster/db/backup", "/api/system/db/backup"):
            return ("any_perm", ("system.backup",), active_instance_id)

        # 4. Gestión de roles (`roles.manage`, lectura también con `users.manage`)
        if norm_path == "/api/roles" and method == "GET":
            return ("any_perm", ("roles.manage", "users.manage"), active_instance_id)
        if norm_path == "/api/roles" or norm_path.startswith("/api/roles/"):
            return ("any_perm", ("roles.manage",), active_instance_id)

        # 5. Gestión de usuarios (`users.manage`; cambio de contraseña propio permitido)
        if norm_path.startswith("/api/users/") and norm_path.endswith("/password") and method == "POST":
            return ("self_or_perm", ("users.manage",), active_instance_id)
        if norm_path == "/api/users" or norm_path.startswith("/api/users/"):
            return ("any_perm", ("users.manage",), active_instance_id)

        # 6. Consola RCON (`console`)
        if (method == "GET" and norm_path == "/api/server/commands") or (
            method == "POST" and norm_path == "/api/server/command"
        ):
            return ("any_perm", ("console",), active_instance_id)

        # 7. Control de energía y acciones del servidor (`power`)
        if method == "POST" and norm_path in cls.POWER_SERVER_POST_PATHS:
            return ("any_perm", ("power",), active_instance_id)

        # 8. Rutas de clúster específicas por instancia y globales
        if norm_path.startswith("/api/cluster/instances/"):
            parts = norm_path.split("/")
            # /api/cluster/instances/{instance_id}[/{action}]
            if len(parts) == 6:
                path_iid = sanitize_instance_id(parts[4], default=active_instance_id)
                action = parts[5]
                if method == "POST" and action in ("start", "stop", "restart"):
                    return ("any_perm", ("power",), path_iid)
                if method == "POST" and action == "command":
                    return ("any_perm", ("console",), path_iid)
            elif len(parts) == 5 and method in ("PUT", "DELETE"):
                return ("any_perm", ("cluster",), active_instance_id)

        if method == "POST" and norm_path in ("/api/cluster/start_all", "/api/cluster/stop_all"):
            return ("any_perm", ("power",), "*")

        if (
            (method == "POST" and norm_path == "/api/cluster/instances")
            or (method == "POST" and norm_path == "/api/cluster/sync_rates")
            or (method == "GET" and norm_path == "/api/cluster/tributes")
            or (method == "DELETE" and norm_path.startswith("/api/cluster/tributes/"))
        ):
            return ("any_perm", ("cluster",), active_instance_id)

        # 9. Jugadores (`players`)
        if norm_path == "/api/players" or norm_path.startswith("/api/players/"):
            return ("any_perm", ("players",), active_instance_id)

        # 10. Archivos (`files`)
        if norm_path == "/api/files" or norm_path.startswith("/api/files/"):
            return ("any_perm", ("files",), active_instance_id)

        # 11. Respaldos (`backups`)
        if norm_path == "/api/backups" or norm_path.startswith("/api/backups/"):
            return ("any_perm", ("backups",), active_instance_id)

        # 12. Tareas (`tasks`)
        if norm_path == "/api/tasks" or norm_path.startswith("/api/tasks/"):
            return ("any_perm", ("tasks",), active_instance_id)

        # 13. Mods (`mods`)
        if norm_path == "/api/mods" or norm_path.startswith("/api/mods/"):
            return ("any_perm", ("mods",), active_instance_id)

        # 14. Ajustes, webhooks, instalación y borrado de auditoría (`settings`)
        if (
            norm_path in ("/api/settings", "/api/server/settings")
            or (method == "POST" and norm_path == "/api/server/install")
            or norm_path == "/api/webhooks"
            or norm_path.startswith("/api/webhooks/")
            or norm_path == "/api/notifications"
            or norm_path.startswith("/api/notifications/")
            or (method == "DELETE" and norm_path == "/api/activity")
        ):
            return ("any_perm", ("settings",), active_instance_id)

        # 15. Registros, diagnóstico y alertas (`logs`)
        if (method == "GET" and norm_path in cls.LOGS_GET_PATHS) or (
            method == "POST"
            and norm_path.startswith("/api/server/alerts/")
            and norm_path.endswith("/dismiss")
        ):
            return ("any_perm", ("logs",), active_instance_id)

        # 16. Default-deny para cualquier otra ruta `/api/*` no listada
        return ("deny", (), active_instance_id)

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        raw_path = str(scope.get("path") or "/")
        norm_path = raw_path.rstrip("/") or "/"
        method = str(scope.get("method") or "GET").upper()

        # Rutas públicas y vistas HTML manejadas por sus handlers (`/` redirige a `/login` o sirve shell 200)
        if (
            norm_path == "/"
            or norm_path in self.PUBLIC_PATHS
            or norm_path == "/static"
            or norm_path.startswith("/static/")
            or not (norm_path == "/api" or norm_path.startswith("/api/"))
        ):
            await self.app(scope, receive, send)
            return

        # Rutas `/api/*`: autenticar primero fuera del event loop -> 401 si no hay sesión válida
        token = self._extract_session_token(scope)
        actor = await asyncio.to_thread(rbac_manager.resolve_session_actor, token)
        if actor is None:
            if not settings.admin_password and not (await asyncio.to_thread(rbac_manager.has_users)):
                await self.app(scope, receive, send)
                return
            resp = JSONResponse(
                status_code=status.HTTP_401_UNAUTHORIZED,
                content={"detail": "No autorizado. Inicie sesión en el panel."},
            )
            await resp(scope, receive, send)
            return

        # Cachear actor estrictamente por petición en `scope["state"]` (nunca global entre peticiones)
        scope.setdefault("state", {})["rbac_actor"] = actor

        # `owner` o modo legado (BD sin usuarios) tienen acceso completo
        if actor.get("legacy_full_access") or actor["user"].get("is_owner"):
            await self.app(scope, receive, send)
            return

        uid = int(actor["user"]["id"])
        active_instance_id = get_current_instance_id()
        mode, required_perms, target_iid = self._resolve_api_policy(method, norm_path, active_instance_id)

        def _evaluate_rbac_policy() -> tuple[bool, str]:
            if mode == "auth_only":
                return True, ""
            if mode == "instance_access":
                ok = rbac_manager.has_instance_access(uid, target_iid)
                return ok, ("" if ok else f"Sin acceso a la instancia '{target_iid}'.")
            if mode == "self_or_perm":
                parts = norm_path.split("/")
                target_uid: Optional[int] = None
                if len(parts) == 5 and parts[3].isdigit():
                    target_uid = int(parts[3])
                if target_uid is not None and target_uid == uid:
                    return True, ""
                ok = any(
                    rbac_manager.has_permission(uid, perm, instance_id=target_iid)
                    for perm in required_perms
                )
                return ok, "Permisos insuficientes para realizar esta acción."
            if mode == "any_perm":
                ok = any(
                    rbac_manager.has_permission(uid, perm, instance_id=target_iid)
                    for perm in required_perms
                )
                return ok, "Permisos insuficientes para realizar esta acción."
            return False, "Acceso denegado por política RBAC (default-deny)."

        allowed, deny_detail = await asyncio.to_thread(_evaluate_rbac_policy)

        if not allowed:
            resp = JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"detail": deny_detail},
            )
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Ciclo de vida de la aplicación ARK Server Manager."""
    settings.ensure_persisted_secret_key()
    db.bootstrap_and_migrate(settings)
    rbac_manager.bootstrap_defaults(settings)
    metrics_manager.start()
    task_scheduler.start_loop()
    player_manager.start_monitor()

    # Si el proceso del servidor ya está corriendo en el host (ej. reinicio de panel)
    if process_manager._is_ark_process_running():
        if await process_manager.is_server_ready():
            process_manager.status = "RUNNING"
        else:
            process_manager.status = "STARTING"
            asyncio.create_task(process_manager._watch_server_readiness())

    # Autoinicio si el servidor ya está instalado (producción) o si está activo en runtime_config
    autostart_cfg = settings.runtime_config.get("autostart_server", os.getenv("AUTOSTART_SERVER", "true").lower() in ("true", "1", "yes"))
    if autostart_cfg and process_manager.is_installed():
        async def _autostart():
            await asyncio.sleep(2)
            if process_manager.get_status() == "OFFLINE":
                activity_manager.log("Servidor", "Inicio automático activado al arrancar ARK Server Manager")
                await webhook_manager.notify_starting()
                await process_manager.start_server()
        asyncio.create_task(_autostart())

    yield
    player_manager.stop_monitor()
    task_scheduler.stop_loop()
    metrics_manager.stop()
    # Apagado seguro de ARK con guardado de mundo al detener el contenedor (SIGTERM)
    if process_manager._is_ark_process_running():
        try:
            print("[ARK Server Manager] [SEGURIDAD] Contenedor deteniéndose. Ejecutando guardado de mundo (SaveWorld)...")
            await process_manager.stop_server(grace_seconds=15)
        except Exception as e:
            print(f"[ARK Server Manager] Error durante guardado seguro al apagar: {e}")
    await process_manager.rcon.disconnect()
    db.close()


def _safe_json_embed(data: Any) -> str:
    """Serializa un objeto a JSON seguro para incrustar dentro de <script> HTML."""
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )


app = FastAPI(
    title="ARK Server Manager",
    description="Panel Web Ultra-ligero para Servidor de ARK: Survival Evolved",
    version=get_app_version(),
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None
)

# Silenciar logs de acceso repetitivos (GET 200/304 de polling, healthcheck y estáticos)
class _QuietAccessLogFilter:
    _QUIET_EXACT = frozenset({
        "/health",
        "/api/metrics",
        "/api/metrics/global",
        "/api/status",
        "/api/cluster/instances",
        "/api/cluster/status",
        "/api/cluster/tributes",
        "/api/auth/me",
        "/api/auth/2fa/status",
        "/api/auth/passkeys",
        "/api/auth/sessions",
        "/api/notifications/config",
        "/api/notifications/logs",
    })

    def filter(self, record) -> bool:
        try:
            args = record.args
            if isinstance(args, tuple) and len(args) >= 5:
                method = str(args[1]).upper()
                path = str(args[2]).split("?", 1)[0]
                status_code = int(args[4])
                if method == "GET" and status_code in (200, 304):
                    if path in self._QUIET_EXACT or path.startswith("/static/"):
                        return False
        except Exception:
            pass
        return True


def _install_quiet_access_log_filter() -> None:
    import logging

    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _QuietAccessLogFilter) for f in access_logger.filters):
        access_logger.addFilter(_QuietAccessLogFilter())


_install_quiet_access_log_filter()

app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.add_middleware(RbacMiddleware)
app.add_middleware(InstanceContextMiddleware)
app.add_middleware(AppTrafficMiddleware)

# Rutas estáticas y plantillas
web_dir = BASE_DIR / "web"
templates_dir = web_dir / "templates"
static_dir = web_dir / "static"

templates = Jinja2Templates(directory=str(templates_dir))
templates.env.globals["get_app_version"] = get_app_version
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")


@app.get("/health")
async def health_check():
    """Healthcheck endpoint para Docker."""
    return {
        "status": "ok",
        "version": settings.app_version,
        "server_status": process_manager.get_status(),
        "installed": process_manager.is_installed()
    }


# --- Modelos Pydantic para API ---
class InstallServerRequest(BaseModel):
    world: str = "TheIsland"
    session_name: str = "ARK Server"
    server_password: Optional[str] = ""
    admin_password: str = "adminpass"
    max_players: int = 20
    server_pve: bool = False
    xp_multiplier: str = "1.0"
    taming_multiplier: str = "1.0"
    harvest_multiplier: str = "1.0"
    hatch_multiplier: str = "1.0"
    mature_multiplier: str = "1.0"
    mod_ids: Optional[str] = ""

class CommandRequest(BaseModel):
    command: str

class BroadcastRequest(BaseModel):
    message: str

class KickBanRequest(BaseModel):
    steam_id: str

class PlayerMessageRequest(BaseModel):
    steam_id: str
    message: str

class ModsUpdateRequest(BaseModel):
    mod_ids: str

class RestartCountdownRequest(BaseModel):
    minutes: int = 5


# --- Rutas de Vistas HTML ---
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    if not is_authenticated(request):
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    
    settings_data = await asyncio.to_thread(ark_settings_manager.get_all_settings)
    current_metrics = await metrics_manager.get_current_metrics_async()
    is_installed = process_manager.is_installed()
    server_status = process_manager.get_status()
    theme = settings.runtime_config.get("theme", "dark")
    tz = os.getenv("TZ", "America/Guayaquil")

    stats_payload = {
        "status": server_status,
        "is_installed": is_installed,
        "metrics": current_metrics,
        "max_players": settings_data["server"]["max_players"],
        "server_port": settings.server_port,
        "rcon_port": settings.rcon_port,
        "query_port": settings.query_port,
    }
    cfg_payload = {
        "session_name": settings_data["server"]["session_name"],
        "world": settings_data["server"]["world"],
        "max_players": settings_data["server"]["max_players"],
        "theme": theme,
        "timezone": tz,
        "server_port": settings.server_port,
        "rcon_port": settings.rcon_port,
        "query_port": settings.query_port,
    }
    ark_ctx_payload = {
        "app_name": "ARK Server Manager",
        "app_version": get_app_version(),
        "instance_id": "main",
        "cluster_id": settings.cluster_id,
        "is_installed": is_installed,
        "status": server_status,
        "world": settings_data["server"]["world"],
        "server_port": settings.server_port,
        "query_port": settings.query_port,
        "rcon_port": settings.rcon_port,
    }
    
    return templates.TemplateResponse(
        request=request,
        name="index.html",
        context={
            "session_name": settings_data["server"]["session_name"],
            "world": settings_data["server"]["world"],
            "status": server_status,
            "is_installed": is_installed,
            "metrics": current_metrics,
            "max_players": settings_data["server"]["max_players"],
            "theme": theme,
            "timezone": tz,
            "server_port": settings.server_port,
            "rcon_port": settings.rcon_port,
            "query_port": settings.query_port,
            "stats_json": _safe_json_embed(stats_payload),
            "cfg_json": _safe_json_embed(cfg_payload),
            "ark_ctx_json": _safe_json_embed(ark_ctx_payload),
        }
    )

@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    if is_authenticated(request):
        return RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": None, "mfa_required": False, "mfa_token": "", "mfa_username": ""},
    )

@app.post("/login")
async def login_post(request: Request, response: Response, username: str = Form(...), password: str = Form(...)):
    client_ip = get_trusted_client_ip(request)
    is_allowed, remaining_sec = check_login_rate_limit(client_ip)
    if not is_allowed:
        remaining_min = max(1, (remaining_sec + 59) // 60)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={
                "error": f"Demasiados intentos fallidos. Su IP ha sido bloqueada temporalmente. Intente nuevamente en {remaining_min} minuto(s).",
                "mfa_required": False,
                "mfa_token": "",
                "mfa_username": "",
            },
            status_code=status.HTTP_429_TOO_MANY_REQUESTS
        )

    token: Optional[str] = None
    authed_username: Optional[str] = None
    authed_user_obj: Optional[Dict[str, Any]] = None

    if rbac_manager.has_users():
        user = rbac_manager.authenticate_user(username, password)
        if user is not None:
            mfa = db.get_user_mfa_state(int(user["id"]))
            if mfa.get("totp_enabled"):
                mfa_token = create_mfa_challenge_token(user)
                return templates.TemplateResponse(
                    request=request,
                    name="login.html",
                    context={
                        "error": None,
                        "mfa_required": True,
                        "mfa_token": mfa_token,
                        "mfa_username": str(user["username"]),
                    },
                    status_code=status.HTTP_200_OK,
                )
            authed_user_obj = user
            authed_username = str(user["username"])
            token = create_session_token(
                authed_username,
                user_id=int(user["id"]),
                role=str(user["role_id"]),
                token_version=int(user["token_version"]),
            )
    elif verify_admin_credentials(username, password):
        authed_username = username.strip()
        token = create_session_token(authed_username)

    if token and authed_username:
        reset_failed_login(client_ip)
        if authed_user_obj is not None:
            account_router.record_login_session(authed_user_obj, token, "password", request)
        activity_manager.log("Seguridad", f"Inicio de sesión correcto para '{authed_username}'", authed_username)
        redirect = RedirectResponse(url="/", status_code=status.HTTP_302_FOUND)
        redirect.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            httponly=True,
            secure=is_https_request(request),
            samesite="lax",
            max_age=3600  # 60 minutos de caducidad
        )
        return redirect

    lockout_sec = record_failed_login(client_ip)
    if lockout_sec > 0:
        err_msg = "Ha superado el límite de 5 intentos fallidos. Su IP ha sido bloqueada por 10 minutos."
        activity_manager.log("Seguridad", f"IP {client_ip} bloqueada por 10 minutos tras 5 intentos fallidos", "Sistema")
        status_code = status.HTTP_429_TOO_MANY_REQUESTS
    else:
        err_msg = "Usuario o contraseña incorrectos."
        activity_manager.log("Seguridad", f"Fallo de contraseña desde IP {client_ip}", "Anónimo")
        status_code = status.HTTP_401_UNAUTHORIZED

    return templates.TemplateResponse(
        request=request,
        name="login.html",
        context={"error": err_msg, "mfa_required": False, "mfa_token": "", "mfa_username": ""},
        status_code=status_code
    )

@app.get("/logout")
async def logout(request: Request):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        revoke_session_token(token)
    res = RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)
    res.delete_cookie(SESSION_COOKIE_NAME)
    return res


# --- WebSocket de Consola en Tiempo Real (Unificado vía InstanceContext + InstanceRegistry) ---
@app.websocket("/ws/console")
async def websocket_console(websocket: WebSocket):
    # Protección de Seguridad: Validar autenticación de sesión y permiso RBAC `console` en la instancia activa
    instance_id = get_current_instance_id()
    token = websocket.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        auth_header = websocket.headers.get("authorization") or ""
        if auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1].strip()

    actor = rbac_manager.resolve_session_actor(token)
    if actor is None:
        if settings.admin_password or rbac_manager.has_users():
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return
    elif not actor.get("legacy_full_access"):
        uid = int(actor["user"]["id"])
        if not rbac_manager.has_permission(uid, "console", instance_id=instance_id):
            await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
            return

    await websocket.accept()
    runtime = instance_registry.get_current()
    runtime.connected_websockets.add(websocket)
    for line in runtime.get_logs():
        try:
            await websocket.send_text(line)
        except Exception:
            break
    try:
        while True:
            cmd = await websocket.receive_text()
            if cmd:
                await process_manager.send_command(cmd, instance_id=runtime.instance_id)
    except WebSocketDisconnect:
        pass
    finally:
        runtime.connected_websockets.discard(websocket)


# --- Endpoints de API (Control de Servidor) ---
@app.get("/api/status", dependencies=[Depends(require_auth)])
async def api_status():
    runtime = process_manager.get_runtime()
    players = await player_manager.get_online_players(runtime.instance_id)
    metrics = await metrics_manager.get_current_metrics_async()
    server_status = process_manager.get_status(runtime.instance_id)
    return {
        "instance_id": runtime.instance_id,
        "status": server_status,
        "crash_loop_stopped": process_manager.is_crash_loop_stopped(runtime.instance_id),
        "is_installed": process_manager.is_installed(runtime.instance_id),
        "players_online": len(players),
        "max_players": runtime.max_players,
        "world": runtime.map_name,
        "session_name": runtime.session_name,
        "metrics": metrics
    }


@app.get("/api/diagnostics/latest", dependencies=[Depends(require_auth)])
async def api_diagnostics_latest():
    """Analiza el tramo reciente de ShooterGame.log de la instancia activa."""
    instance_id = get_current_instance_id()
    report = diagnostic_manager.analyze_latest(instance_id=instance_id)
    report["server_status"] = process_manager.get_status(instance_id)
    report["crash_loop_stopped"] = process_manager.is_crash_loop_stopped(instance_id)
    return report

@app.post("/api/server/install", dependencies=[Depends(require_auth)])
async def api_server_install(req: InstallServerRequest):
    """Guarda la configuración personalizada y comienza la descarga e instalación del servidor."""
    settings.world = req.world
    settings.session_name = req.session_name
    settings.server_password = req.server_password or ""
    settings.admin_ark_password = req.admin_password
    settings.max_players = req.max_players

    # Guardar en GameUserSettings.ini, Game.ini y runtime_config
    ark_settings_manager.save_settings({
        "server": {
            "world": req.world,
            "session_name": req.session_name,
            "server_password": req.server_password or "",
            "admin_password": req.admin_password,
            "max_players": req.max_players,
            "mod_ids": req.mod_ids or ""
        },
        "multipliers": {
            "xp": req.xp_multiplier,
            "taming": req.taming_multiplier,
            "harvest": req.harvest_multiplier,
            "hatch": req.hatch_multiplier,
            "mature": req.mature_multiplier
        },
        "rules": {
            "pve_mode": req.server_pve
        }
    })

    # Actualizar nombre y mapa de la instancia principal en el clúster
    if "main" in cluster_manager._instances:
        map_title = "The Island" if req.world.lower() == "theisland" else req.world
        cluster_manager._instances["main"]["map"] = req.world
        cluster_manager._instances["main"]["name"] = f"Principal ({map_title})"
        cluster_manager._instances["main"]["session_name"] = req.session_name
        cluster_manager._instances["main"]["max_players"] = req.max_players
        cluster_manager._save_instances()

    activity_manager.log("Instalación", f"Iniciando instalación del servidor en mapa '{req.world}'...")
    asyncio.create_task(process_manager.install_server())
    return {"success": True, "message": "Instalación del servidor de ARK iniciada."}

@app.post("/api/server/start", dependencies=[Depends(require_auth)])
async def api_server_start():
    activity_manager.log("Servidor", "Iniciando servidor de ARK...")
    ok = await process_manager.start_server()
    if ok:
        await webhook_manager.notify_starting()
    return {"success": ok, "status": process_manager.get_status()}

@app.post("/api/server/stop", dependencies=[Depends(require_auth)])
async def api_server_stop():
    activity_manager.log("Servidor", "Deteniendo servidor de ARK...")
    ok = await process_manager.stop_server()
    if ok:
        await webhook_manager.notify_server_status(False)
    return {"success": ok, "status": process_manager.get_status()}

@app.post("/api/server/restart", dependencies=[Depends(require_auth)])
async def api_server_restart():
    activity_manager.log("Servidor", "Reiniciando servidor de ARK...")
    ok = await process_manager.restart_server()
    return {"success": ok, "status": process_manager.get_status()}

@app.post("/api/server/restart_safe", dependencies=[Depends(require_auth)])
async def api_server_restart_safe(req: RestartCountdownRequest):
    activity_manager.log("Servidor", f"Reinicio seguro programado en {req.minutes} minutos...")
    asyncio.create_task(task_scheduler.trigger_safe_restart(req.minutes))
    return {"success": True, "message": f"Reinicio iniciado con cuenta regresiva de {req.minutes} min."}

ARK_RCON_COMMANDS: List[Dict[str, Any]] = [
    {"name": "SaveWorld", "usage": "SaveWorld", "description": "Guarda el estado actual del mundo en disco.", "category": "server", "accepts_player": False},
    {"name": "DestroyWildDinos", "usage": "DestroyWildDinos", "description": "Elimina todos los dinosaurios salvajes para regenerar spawns.", "category": "world", "accepts_player": False},
    {"name": "Broadcast", "usage": "Broadcast <mensaje>", "description": "Envía un mensaje flotante a todos los jugadores.", "category": "chat", "accepts_player": False},
    {"name": "ServerChat", "usage": "ServerChat <mensaje>", "description": "Envía un mensaje global en el chat del servidor.", "category": "chat", "accepts_player": False},
    {"name": "ServerChatTo", "usage": "ServerChatTo <SteamID> <mensaje>", "description": "Envía un mensaje privado por SteamID.", "category": "chat", "accepts_player": True},
    {"name": "ServerChatToPlayer", "usage": "ServerChatToPlayer <PlayerName> <mensaje>", "description": "Envía un mensaje privado por nombre de jugador.", "category": "chat", "accepts_player": True},
    {"name": "ListPlayers", "usage": "ListPlayers", "description": "Lista los supervivientes conectados con su SteamID.", "category": "players", "accepts_player": False},
    {"name": "GetChat", "usage": "GetChat", "description": "Muestra los últimos mensajes del chat in-game.", "category": "chat", "accepts_player": False},
    {"name": "KickPlayer", "usage": "KickPlayer <SteamID>", "description": "Expulsa a un jugador conectado del servidor.", "category": "moderation", "accepts_player": True},
    {"name": "BanPlayer", "usage": "BanPlayer <SteamID>", "description": "Banea permanentemente a un jugador por SteamID.", "category": "moderation", "accepts_player": True},
    {"name": "UnbanPlayer", "usage": "UnbanPlayer <SteamID>", "description": "Desbanea a un jugador previamente sancionado.", "category": "moderation", "accepts_player": True},
    {"name": "DoExit", "usage": "DoExit", "description": "Detiene el servidor de ARK de forma ordenada.", "category": "server", "accepts_player": False},
    {"name": "SetTimeOfDay", "usage": "SetTimeOfDay <HH:MM>", "description": "Cambia la hora actual del mundo (ej. 08:00, 22:00).", "category": "world", "accepts_player": False},
    {"name": "GiveItemNumToPlayer", "usage": "GiveItemNumToPlayer <PlayerID> <ItemNum> <Qty> <Quality> <ForceBP>", "description": "Entrega un ítem por ID numérico a un jugador.", "category": "items", "accepts_player": True},
    {"name": "GiveItemToPlayer", "usage": "GiveItemToPlayer <PlayerID> <BlueprintPath> <Qty> <Quality> <ForceBP>", "description": "Entrega un ítem por Blueprint a un jugador.", "category": "items", "accepts_player": True},
    {"name": "GiveExpToPlayer", "usage": "GiveExpToPlayer <PlayerID> <Amount> <FromTribe> <PreventShare>", "description": "Otorga experiencia a un jugador.", "category": "players", "accepts_player": True},
    {"name": "AllowPlayerToJoinNoCheck", "usage": "AllowPlayerToJoinNoCheck <SteamID>", "description": "Añade un SteamID a la lista blanca.", "category": "moderation", "accepts_player": True},
    {"name": "DisallowPlayerToJoinNoCheck", "usage": "DisallowPlayerToJoinNoCheck <SteamID>", "description": "Quita un SteamID de la lista blanca.", "category": "moderation", "accepts_player": True},
    {"name": "RenamePlayer", "usage": "RenamePlayer <OldName> <NewName>", "description": "Cambia el nombre de un superviviente.", "category": "players", "accepts_player": True},
    {"name": "RenameTribe", "usage": "RenameTribe <OldName> <NewName>", "description": "Cambia el nombre de una tribu.", "category": "players", "accepts_player": False},
    {"name": "ForcePlayerToJoinTargetTribe", "usage": "ForcePlayerToJoinTargetTribe <PlayerID>", "description": "Mueve un jugador a la tribu objetivo.", "category": "players", "accepts_player": True},
    {"name": "SetMessageOfTheDay", "usage": "SetMessageOfTheDay <mensaje>", "description": "Define el mensaje del día al conectar.", "category": "server", "accepts_player": False},
    {"name": "ShowMessageOfTheDay", "usage": "ShowMessageOfTheDay", "description": "Muestra el mensaje del día actual.", "category": "server", "accepts_player": False},
    {"name": "DestroyAll", "usage": "DestroyAll <ClassName>", "description": "Elimina entidades de la clase indicada (ej. DroppedItemGeneric_C).", "category": "world", "accepts_player": False},
    {"name": "DestroyAllEnemies", "usage": "DestroyAllEnemies", "description": "Elimina todos los dinosaurios y enemigos del mapa.", "category": "world", "accepts_player": False},
    {"name": "DestroyUnconnectedWaterPipes", "usage": "DestroyUnconnectedWaterPipes true", "description": "Elimina tuberías/cables desconectados.", "category": "world", "accepts_player": False},
    {"name": "Slomo", "usage": "Slomo <velocidad>", "description": "Ajusta la velocidad de simulación (0 = pausa, 1 = normal).", "category": "world", "accepts_player": False},
    {"name": "TeleportPlayerIDToMe", "usage": "TeleportPlayerIDToMe <PlayerID>", "description": "Teletransporta un jugador a tu posición.", "category": "players", "accepts_player": True},
    {"name": "TeleportToPlayer", "usage": "TeleportToPlayer <PlayerID>", "description": "Te teletransporta hacia el jugador indicado.", "category": "players", "accepts_player": True},
    {"name": "KillPlayer", "usage": "KillPlayer <PlayerID>", "description": "Elimina al superviviente indicado.", "category": "moderation", "accepts_player": True},
    {"name": "GetGameLog", "usage": "GetGameLog", "description": "Obtiene las entradas recientes del registro de juego.", "category": "server", "accepts_player": False},
    {"name": "GetTribeIdPlayerList", "usage": "GetTribeIdPlayerList <TribeID>", "description": "Lista los jugadores de una tribu.", "category": "players", "accepts_player": False},
    {"name": "GetTribeLog", "usage": "GetTribeLog <TribeID>", "description": "Muestra el registro reciente de una tribu.", "category": "players", "accepts_player": False},
    {"name": "ScriptCommand", "usage": "ScriptCommand <comando>", "description": "Ejecuta un comando de script personalizado.", "category": "server", "accepts_player": False},
]


def _get_deduplicated_rcon_commands() -> List[Dict[str, Any]]:
    seen = set()
    unique: List[Dict[str, Any]] = []
    for entry in ARK_RCON_COMMANDS:
        key = str(entry.get("name", "")).strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(dict(entry))
    return unique


@app.get("/api/server/commands", dependencies=[Depends(require_auth)])
async def api_server_commands():
    """Devuelve el catálogo sin duplicados de comandos RCON de ARK y jugadores online."""
    commands = _get_deduplicated_rcon_commands()
    players_out: List[Dict[str, str]] = []
    server_status = process_manager.get_status()

    try:
        if server_status == "RUNNING":
            raw_players = await player_manager.get_online_players()
            seen_players = set()
            for p in raw_players or []:
                name = str(p.get("name", "")).strip()
                steam_id = str(p.get("steam_id", "")).strip()
                if not name and not steam_id:
                    continue
                if name.startswith("Error") or "Connection refused" in name:
                    continue
                dedupe_key = f"{steam_id.lower()}|{name.lower()}"
                if dedupe_key in seen_players:
                    continue
                seen_players.add(dedupe_key)
                players_out.append({
                    "name": name or "Superviviente",
                    "steam_id": steam_id or "Desconocido",
                    "status": "online",
                })
    except Exception:
        players_out = []

    return {
        "commands": commands,
        "command_names": [c["name"] for c in commands],
        "players": players_out,
        "server_status": server_status,
        "count": len(commands),
    }


@app.post("/api/server/command", dependencies=[Depends(require_auth)])
async def api_server_command(req: CommandRequest):
    resp = await process_manager.send_command(req.command)
    activity_manager.log("Consola", f"Comando: {req.command}")
    return {"response": resp}

@app.post("/api/server/saveworld", dependencies=[Depends(require_auth)])
async def api_server_saveworld():
    resp = await process_manager.rcon.save_world()
    activity_manager.log("ARK", "SaveWorld ejecutado")
    return {"success": True, "response": resp}

@app.post("/api/server/dinowipe", dependencies=[Depends(require_auth)])
async def api_server_dinowipe():
    resp = await process_manager.rcon.wipe_wild_dinos()
    activity_manager.log("ARK", "DestroyWildDinos (Dino Wipe) ejecutado")
    await webhook_manager.notify_dino_wipe()
    return {"success": True, "response": resp}

@app.post("/api/server/broadcast", dependencies=[Depends(require_auth)])
async def api_server_broadcast(req: BroadcastRequest):
    resp = await process_manager.rcon.broadcast(req.message)
    activity_manager.log("ARK", f"Broadcast: '{req.message}'")
    return {"success": True, "response": resp}


# --- Endpoints de Logs del Servidor y Mods ---
@app.get("/api/server/logs/download", dependencies=[Depends(require_auth)])
async def api_download_logs():
    """Permite descargar el log completo del servidor de ARK de la instancia activa."""
    runtime = process_manager.get_runtime()
    paths = process_manager.get_paths(runtime.instance_id)
    log_path = Path(paths["log_file"])
    allowed_dir = (
        Path(paths["saved_root"]).resolve()
        if runtime.instance_id == DEFAULT_INSTANCE_ID
        else Path(paths["save_dir"]).resolve()
    )

    safe_exists = False
    if not log_path.is_symlink() and log_path.exists() and log_path.is_file():
        try:
            log_path.resolve().relative_to(allowed_dir)
            safe_exists = True
        except ValueError:
            safe_exists = False

    if safe_exists:
        return FileResponse(
            path=str(log_path),
            filename=log_path.name or "ShooterGame.log",
            media_type="text/plain"
        )
    logs = runtime.get_logs()
    content = "\n".join(logs) if logs else "[ARK Server Manager] No hay registros disponibles aún."
    return Response(
        content=content,
        media_type="text/plain",
        headers={"Content-Disposition": "attachment; filename=ShooterGame.log"}
    )

@app.get("/api/mods", dependencies=[Depends(require_auth)])
async def api_get_mods():
    """Obtiene la lista de mods configurados."""
    cfg = settings.runtime_config
    mod_ids_str = cfg.get("mod_ids", os.getenv("MOD_IDS", "")).strip()
    mods = [m.strip() for m in mod_ids_str.split(",") if m.strip()]
    return {
        "mod_ids_raw": mod_ids_str,
        "mods": mods,
        "count": len(mods)
    }

@app.post("/api/mods", dependencies=[Depends(require_auth)])
async def api_save_mods(req: ModsUpdateRequest):
    """Guarda la lista de mods en la configuración activa y arkmanager.cfg."""
    raw_mods = ",".join([m.strip() for m in req.mod_ids.split(",") if m.strip()])
    settings.runtime_config["mod_ids"] = raw_mods
    settings.save_runtime_config({"mod_ids": raw_mods})

    cfg_file = Path("/etc/arkmanager/arkmanager.cfg")
    if cfg_file.exists():
        try:
            lines = cfg_file.read_text(encoding="utf-8").splitlines()
            new_lines = [line for line in lines if not line.startswith("ark_GameModIds=")]
            if raw_mods:
                new_lines.append(f'ark_GameModIds="{raw_mods}"')
            cfg_file.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
        except Exception:
            pass

    count = len(raw_mods.split(",")) if raw_mods else 0
    activity_manager.log("Mods", f"Lista de mods actualizada ({count} mods configurados)")
    return {"success": True, "mod_ids": raw_mods, "count": count}

@app.post("/api/mods/update", dependencies=[Depends(require_auth)])
async def api_update_mods():
    """Ejecuta la actualización y descarga de mods en segundo plano."""
    activity_manager.log("Mods", "Iniciando verificación y actualización de mods...")
    await process_manager.broadcast_log("[ARK Server Manager] Comprobando y actualizando mods de Steam Workshop...")
    if shutil.which("arkmanager"):
        async def _run_update():
            proc = await asyncio.create_subprocess_exec(
                "arkmanager", "update", "--no-background", "--update-mods", "@main",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT
            )
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                await process_manager.broadcast_log(f"[ArkManager] {line.decode('utf-8', errors='replace').rstrip()}")
            await proc.wait()
            await process_manager.broadcast_log("[ARK Server Manager] Actualización de mods finalizada.")
        asyncio.create_task(_run_update())
        return {"success": True, "message": "Actualización de mods iniciada en segundo plano."}
    else:
        await process_manager.broadcast_log("[ARK Server Manager] Simulación: Mods actualizados correctamente.")
        return {"success": True, "message": "Simulación: Mods actualizados."}


# --- Endpoints de Jugadores ---
@app.get("/api/players", dependencies=[Depends(require_auth)])
async def api_players():
    online = await player_manager.get_online_players()
    history = await asyncio.to_thread(player_manager.get_all_history)
    return {
        "online": online,
        "online_count": len(online),
        "history": history
    }

@app.post("/api/players/message", dependencies=[Depends(require_auth)])
async def api_player_message(req: PlayerMessageRequest):
    resp = await player_manager.message_player(req.steam_id, req.message)
    activity_manager.log("Jugadores", f"Mensaje privado a {req.steam_id}: {req.message}")
    return {"success": True, "response": resp}

@app.post("/api/players/kick", dependencies=[Depends(require_auth)])
async def api_player_kick(req: KickBanRequest):
    resp = await player_manager.kick(req.steam_id)
    activity_manager.log("Jugadores", f"Superviviente expulsado: {req.steam_id}")
    return {"success": True, "response": resp}

@app.post("/api/players/ban", dependencies=[Depends(require_auth)])
async def api_player_ban(req: KickBanRequest):
    resp = await player_manager.ban(req.steam_id)
    activity_manager.log("Jugadores", f"Superviviente baneado: {req.steam_id}")
    return {"success": True, "response": resp}

@app.post("/api/players/unban", dependencies=[Depends(require_auth)])
async def api_player_unban(req: KickBanRequest):
    resp = await player_manager.unban(req.steam_id)
    activity_manager.log("Jugadores", f"Superviviente desbaneado: {req.steam_id}")
    return {"success": True, "response": resp}


# --- Endpoints de Métricas ---
@app.get("/api/metrics", dependencies=[Depends(require_auth)])
async def api_metrics():
    curr = dict(await metrics_manager.get_current_metrics_async())
    try:
        players = await player_manager.get_online_players()
        curr["players_online"] = len(players)
    except Exception:
        curr["players_online"] = 0
    curr["max_players"] = settings.max_players
    net_stats = await asyncio.to_thread(metrics_manager.get_network_stats)
    return {
        "current": curr,
        "network": net_stats,
        "history": metrics_manager.get_history()
    }


@app.get("/api/metrics/global")
async def api_metrics_global(request: Request):
    """Monitor global: recursos del contenedor, red RX/TX y telemetría por servidor (filtrada por RBAC)."""
    if not getattr(request.state, "rbac_actor", None) and not is_authenticated(request):
        raise HTTPException(status_code=401, detail="No autorizado. Inicie sesión en el panel.")
    curr = await metrics_manager.get_current_metrics_async()
    net_stats = await asyncio.to_thread(metrics_manager.get_network_stats)
    instances = []
    for inst in await asyncio.to_thread(cluster_router._list_enriched_instances, request):
        instances.append({
            "id": inst.get("id"),
            "name": inst.get("name") or inst.get("map") or inst.get("id"),
            "map": inst.get("map"),
            "status": inst.get("status"),
            "players_online": int(inst.get("players_online") or 0),
            "max_players": int(inst.get("max_players") or 0),
            "ram_gb": float(inst.get("ram_gb") or 0.0),
        })
    return {
        "timestamp": time.strftime("%H:%M:%S"),
        "current": curr,
        "network": net_stats,
        "instances": instances,
        "online_instances": sum(1 for i in instances if i["status"] == "RUNNING"),
        "total_instances": len(instances),
        "players_online_total": sum(i["players_online"] for i in instances),
    }


# --- Endpoints de Webhooks Discord ---
@app.get("/api/webhooks", dependencies=[Depends(require_auth)])
async def api_get_webhooks():
    cfg = settings.runtime_config
    events = cfg.get("discord_events", {
        "start": True,
        "starting": True,
        "shutdown": True,
        "shutdown_warn": True,
        "backup": True,
        "dino_wipe": True,
        "restart": True,
        "players": False
    })
    return {
        "url": cfg.get("discord_webhook_url", "") or os.getenv("DISCORD_WEBHOOK_URL", ""),
        "language": cfg.get("discord_language", "es"),
        "events": events
    }

@app.post("/api/webhooks", dependencies=[Depends(require_auth)])
async def api_save_webhooks(req: Dict[str, Any]):
    url = req.get("url", "").strip()
    lang = req.get("language", "es").strip().lower()
    events = req.get("events", {})
    settings.save_runtime_config({
        "discord_webhook_url": url,
        "discord_language": lang,
        "discord_events": events
    })
    activity_manager.log("Webhooks", f"Configuración de Webhook guardada (Idioma: {lang})")
    return {"success": True}

@app.post("/api/webhooks/test", dependencies=[Depends(require_auth)])
async def api_test_webhook():
    ok = await webhook_manager.send_discord_embed("TEST", "¡Notificación de prueba entregada con éxito desde el panel web de ARK Server Manager!")
    if ok:
        activity_manager.log("Webhooks", "Notificación de prueba enviada a Discord con éxito")
        return {"success": True}
    return {"success": False, "error": "No se pudo entregar el mensaje. Verifica que la URL del Webhook sea válida."}

# --- Routers Modulares ---
app.include_router(account_router.router)
app.include_router(activity_router.router)
app.include_router(backups_router.router)
app.include_router(cluster_router.router)
app.include_router(cluster_system_router)
app.include_router(files_router.router)
app.include_router(notifications_router.router)
app.include_router(settings_router.router)
app.include_router(tasks_router.router)
app.include_router(users_router.router)

