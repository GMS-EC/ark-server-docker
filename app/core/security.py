import hmac
import hashlib
import base64
import json
import os
import secrets
import time
from typing import Optional, Dict, Any, Tuple
from fastapi import Request, HTTPException, status
from app.config import settings

SESSION_COOKIE_NAME = "ark_session"
SESSION_DURATION_SECONDS = 60 * 60  # 60 minutos de caducidad de sesión
SESSION_V2_PREFIX = "v2."
MAX_LOGIN_ATTEMPTS = 5
LOCKOUT_DURATION_SECONDS = 10 * 60  # 10 minutos de bloqueo
ATTEMPT_WINDOW_SECONDS = 15 * 60    # Ventana de 15 minutos para contabilizar intentos
MAX_IP_TRACKER_ENTRIES = 1000       # Límite superior para evitar crecimiento indefinido en memoria

# In-memory tracking: { key: { "attempts": [float, ...], "locked_until": float } }
_ip_security_tracker: Dict[str, Dict[str, Any]] = {}


def is_auth_bypassed() -> bool:
    """Solo permite acceso sin contraseña cuando PANEL_PASSWORD está vacío y ALLOW_EMPTY_PASSWORD=true."""
    if settings.admin_password:
        return False
    return os.getenv("ALLOW_EMPTY_PASSWORD", "").strip().lower() in ("1", "true", "yes")


def is_https_request(request: Request) -> bool:
    """Determina si la petición llegó por HTTPS (directa o detrás de proxy)."""
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if proto == "https":
        return True
    return str(getattr(request.url, "scheme", "") or "").lower() == "https"


def get_trusted_client_ip(request: Request) -> str:
    """Obtiene la IP del cliente sin confiar en X-Forwarded-For salvo TRUST_PROXY_HEADERS=true."""
    trust_proxy = os.getenv("TRUST_PROXY_HEADERS", "").strip().lower() in ("1", "true", "yes")
    if trust_proxy:
        fwd = request.headers.get("x-forwarded-for")
        if fwd:
            first = fwd.split(",")[0].strip()
            if first:
                return first
    return request.client.host if request.client else "unknown"


def _prune_ip_security_tracker(now: float) -> None:
    """Elimina entradas expiradas y acota el tamaño total de _ip_security_tracker."""
    stale_keys = []
    for key, rec in _ip_security_tracker.items():
        locked_until = float(rec.get("locked_until", 0.0) or 0.0)
        attempts = [t for t in rec.get("attempts", []) if now - t < ATTEMPT_WINDOW_SECONDS]
        rec["attempts"] = attempts
        if locked_until <= now and not attempts:
            stale_keys.append(key)
    for key in stale_keys:
        _ip_security_tracker.pop(key, None)

    while len(_ip_security_tracker) > MAX_IP_TRACKER_ENTRIES:
        oldest_key = next(iter(_ip_security_tracker))
        _ip_security_tracker.pop(oldest_key, None)


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64url_decode(data: str) -> bytes:
    pad = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def _extract_token_expiry(token: str) -> float:
    """Obtiene la marca de expiración del token (legado o v2) o usa la caducidad por defecto."""
    default_exp = time.time() + SESSION_DURATION_SECONDS
    try:
        if isinstance(token, str) and token.startswith(SESSION_V2_PREFIX):
            parts = token.split(".")
            if len(parts) == 3:
                payload_obj = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
                if isinstance(payload_obj, dict) and "iat" in payload_obj:
                    return float(int(payload_obj["iat"]) + SESSION_DURATION_SECONDS)
            return default_exp

        raw = base64.urlsafe_b64decode(token.encode()).decode()
        parts = raw.split(":")
        if len(parts) == 3:
            issued_at = int(parts[1])
            return float(issued_at + SESSION_DURATION_SECONDS)
    except Exception:
        pass
    return default_exp


def revoke_session_token(token: str, expires_at: Optional[float] = None) -> bool:
    """Persiste el hash del token revocado en SQLite (`revoked_tokens` y `user_sessions`)."""
    if not token or not str(token).strip():
        return False
    exp = float(expires_at) if expires_at is not None else _extract_token_expiry(token)
    try:
        from app.core.database import db
        db.add_revoked_token(str(token), expires_at=exp)
        db.revoke_session_by_token(str(token))
        db.prune_revoked_tokens()
        return True
    except Exception:
        return False


def revoke_user_sessions(user_id: int) -> Optional[int]:
    """Revoca todas las sesiones activas de un usuario incrementando `token_version` y marcando `user_sessions`."""
    try:
        from app.core.database import db
        if not (db._initialized or db.db_path.exists()):
            return None
        new_tv = db.increment_user_token_version(int(user_id))
        if new_tv is not None:
            db.revoke_other_user_sessions(int(user_id), "")
        return new_tv
    except Exception:
        return None


def is_token_revoked(token: str) -> bool:
    """Comprueba en SQLite si el token ha sido revocado (`revoked_tokens` o `user_sessions`)."""
    if not token or not str(token).strip():
        return False
    try:
        from app.core.database import db
        if not (db._initialized or db.db_path.exists()):
            return False
        if db.is_token_revoked(str(token)):
            return True
        return bool(db.is_session_revoked_by_token(str(token)))
    except Exception:
        return False


def prune_revoked_tokens(max_rows: int = 10000) -> int:
    """Depura tokens revocados expirados en SQLite."""
    try:
        from app.core.database import db
        if not (db._initialized or db.db_path.exists()):
            return 0
        return int(db.prune_revoked_tokens(max_rows=max_rows))
    except Exception:
        return 0


def create_session_token(
    username: str,
    user_id: Optional[int] = None,
    role: Optional[str] = None,
    token_version: Optional[int] = None,
) -> str:
    """
    Genera un token de sesión criptográficamente firmado.
    - Si `user_id`, `role` y `token_version` son None, emite el formato legado
      (`base64url(username:issued_at:hmac)`) para compatibilidad total.
    - Si incluye metadatos RBAC (`user_id`/`role`/`token_version`), emite formato `v2.<b64json>.<hmac>`.
    """
    issued_at = int(time.time())
    if user_id is None and role is None and token_version is None:
        payload = f"{username}:{issued_at}"
        sig = hmac.new(settings.secret_key.encode(), payload.encode(), hashlib.sha256).hexdigest()
        raw = f"{payload}:{sig}"
        return base64.urlsafe_b64encode(raw.encode()).decode()

    payload_dict: Dict[str, Any] = {
        "u": str(username),
        "iat": issued_at,
        "jti": secrets.token_hex(6),
    }
    if user_id is not None:
        payload_dict["uid"] = int(user_id)
    if role is not None:
        payload_dict["role"] = str(role)
    if token_version is not None:
        payload_dict["tv"] = int(token_version)

    payload_b64 = _b64url_encode(
        json.dumps(payload_dict, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{SESSION_V2_PREFIX}{payload_b64}"
    sig = hmac.new(settings.secret_key.encode(), signing_input.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{signing_input}.{sig}"


def _parse_and_verify_signature(token: str) -> Optional[Dict[str, Any]]:
    """Valida estructura, firma HMAC, caducidad y revocación de un token (v2 o legado)."""
    if not isinstance(token, str) or not token.strip():
        return None
    try:
        if token.startswith(SESSION_V2_PREFIX):
            parts = token.split(".")
            if len(parts) != 3:
                return None
            _, payload_b64, signature = parts
            signing_input = f"{SESSION_V2_PREFIX}{payload_b64}"
            expected_sig = hmac.new(
                settings.secret_key.encode(),
                signing_input.encode("ascii"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected_sig, signature):
                return None

            data = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
            if not isinstance(data, dict):
                return None
            username = str(data.get("u") or "").strip()
            issued_at = int(data["iat"])
            if not username:
                return None
            if time.time() - issued_at > SESSION_DURATION_SECONDS:
                return None
            if is_token_revoked(token):
                return None

            uid_val = int(data["uid"]) if data.get("uid") is not None else None
            tv_val = int(data["tv"]) if data.get("tv") is not None else None
            role_val = str(data["role"]) if data.get("role") is not None else None
            return {
                "username": username,
                "issued_at": issued_at,
                "uid": uid_val,
                "role": role_val,
                "token_version": tv_val,
                "legacy": False,
            }

        raw = base64.urlsafe_b64decode(token.encode()).decode()
        parts = raw.split(":")
        if len(parts) != 3:
            return None
        username, issued_at_str, signature = parts
        issued_at = int(issued_at_str)
        if not username:
            return None
        if time.time() - issued_at > SESSION_DURATION_SECONDS:
            return None

        expected_sig = hmac.new(
            settings.secret_key.encode(),
            f"{username}:{issued_at_str}".encode(),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, signature):
            return None
        if is_token_revoked(token):
            return None

        return {
            "username": username,
            "issued_at": issued_at,
            "uid": None,
            "role": None,
            "token_version": None,
            "legacy": True,
        }
    except Exception:
        return None


def get_session_payload(token: str) -> Optional[Dict[str, Any]]:
    """
    Valida un token de sesión y devuelve su payload normalizado si es válido.
    Comprueba firma, caducidad, `revoked_tokens`, y (cuando SQLite está disponible)
    `is_active == 1` y `token_version` contra la tabla `users`.
    """
    payload = _parse_and_verify_signature(token)
    if payload is None:
        return None

    uid = payload.get("uid")
    tv = payload.get("token_version")
    username = payload["username"]

    try:
        from app.core.database import db
        db_ready = bool(db._initialized or db.db_path.exists())
    except Exception:
        db = None  # type: ignore[assignment]
        db_ready = False

    if not db_ready or db is None:
        # Sin BD inicializada: se rechazan tokens con uid (no verificables) y se permiten tokens legados
        return None if uid is not None else payload

    try:
        if uid is not None:
            user = db.get_user(int(uid))
            if not user or not user.get("is_active"):
                return None
            if tv is not None and int(user["token_version"]) != int(tv):
                return None
            payload["username"] = str(user["username"])
            payload["role"] = str(user["role_id"])
            payload["is_owner"] = bool(user["is_owner"])
            payload["token_version"] = int(user["token_version"])
            return payload

        # Token sin uid (legado): validar contra `users` si el usuario existe o si la BD ya tiene usuarios
        user = db.get_user_by_username(username)
        if user is not None:
            if not user.get("is_active"):
                return None
            if tv is not None:
                if int(user["token_version"]) != int(tv):
                    return None
            elif int(user["token_version"]) != 1:
                return None
            payload["uid"] = int(user["id"])
            payload["username"] = str(user["username"])
            payload["role"] = str(user["role_id"])
            payload["is_owner"] = bool(user["is_owner"])
            payload["token_version"] = int(user["token_version"])
            return payload

        if db.count_users() == 0:
            # Compatibilidad heredada: BD sin usuarios sembrados aún
            return payload

        return None
    except Exception:
        return None if uid is not None else payload


def verify_session_token(token: str) -> Optional[str]:
    """Verifica la validez, firma, revocación y estado RBAC (`is_active`/`token_version`) de un token."""
    payload = get_session_payload(token)
    if payload is None:
        return None
    return str(payload["username"])

def verify_admin_credentials(username: str, password: str) -> bool:
    """Comprueba las credenciales del panel de control (fail-closed si no hay ALLOW_EMPTY_PASSWORD=true)."""
    if not settings.admin_password:
        return is_auth_bypassed()
    valid_user = hmac.compare_digest(username.strip(), settings.admin_user.strip())
    valid_pass = hmac.compare_digest(password.strip(), settings.admin_password.strip())
    return valid_user and valid_pass

def is_authenticated(request: Request) -> bool:
    """Verifica si la petición actual está autenticada con token válido."""
    if is_auth_bypassed():
        return True
    if not settings.admin_password:
        return False
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        auth_header = request.headers.get("Authorization")
        if auth_header and auth_header.startswith("Bearer "):
            token = auth_header.split(" ", 1)[1]
    if not token:
        return False
    return verify_session_token(token) is not None

def require_auth(request: Request):
    """Dependencia de FastAPI para proteger endpoints."""
    if not is_authenticated(request):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autorizado. Inicie sesión en el panel."
        )

def check_login_rate_limit(ip: str) -> Tuple[bool, int]:
    """
    Verifica si la IP o clave tiene permitido intentar iniciar sesión.
    Retorna (is_allowed, remaining_lockout_seconds).
    """
    now = time.time()
    _prune_ip_security_tracker(now)
    record = _ip_security_tracker.get(ip)
    if not record:
        return True, 0

    locked_until = record.get("locked_until", 0.0)
    if now < locked_until:
        remaining = int(locked_until - now)
        return False, max(remaining, 1)

    # Filtrar intentos en la ventana activa
    recent_attempts = [t for t in record.get("attempts", []) if now - t < ATTEMPT_WINDOW_SECONDS]
    record["attempts"] = recent_attempts
    return True, 0

def record_failed_login(ip: str) -> int:
    """
    Registra un intento fallido. Tras 5 intentos en la ventana, activa bloqueo de 10 minutos.
    Retorna los segundos de bloqueo si se activó, o 0 si todavía quedan intentos.
    """
    now = time.time()
    _prune_ip_security_tracker(now)
    if ip not in _ip_security_tracker:
        _ip_security_tracker[ip] = {"attempts": [], "locked_until": 0.0}

    record = _ip_security_tracker[ip]
    recent = [t for t in record.get("attempts", []) if now - t < ATTEMPT_WINDOW_SECONDS]
    recent.append(now)
    record["attempts"] = recent

    if len(recent) >= MAX_LOGIN_ATTEMPTS:
        record["locked_until"] = now + LOCKOUT_DURATION_SECONDS
        record["attempts"] = []
        return LOCKOUT_DURATION_SECONDS
    return 0

def reset_failed_login(ip: str) -> None:
    """Limpia el registro de intentos fallidos de una IP tras un login exitoso."""
    _ip_security_tracker.pop(ip, None)
