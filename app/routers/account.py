"""Router de cuenta, 2FA (TOTP), passkeys (WebAuthn) y sesiones."""
from __future__ import annotations

import re
import sqlite3
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.core.activity_manager import activity_manager
from app.core.database import db
from app.core.mfa import (
    build_otpauth_uri,
    build_qr_svg_data_uri,
    create_passkey_login_options,
    create_passkey_registration_options,
    generate_backup_codes,
    generate_totp_secret,
    is_webauthn_available,
    pop_pending_totp,
    store_pending_totp,
    verify_and_consume_backup_code,
    verify_mfa_challenge_token,
    verify_passkey_login,
    verify_passkey_registration,
    verify_totp_code,
)
from app.core.rbac_manager import rbac_manager
from app.core.security import (
    SESSION_COOKIE_NAME,
    SESSION_DURATION_SECONDS,
    check_login_rate_limit,
    create_session_token,
    get_trusted_client_ip,
    is_https_request,
    record_failed_login,
    require_auth,
    reset_failed_login,
    revoke_session_token,
)

router = APIRouter(tags=["account"])

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# Pydantic Models
class UpdateProfileRequest(BaseModel):
    display_name: str = Field(default="", max_length=64)
    email: str = Field(default="", max_length=160)
    contact: str = Field(default="", max_length=80)


class Confirm2FARequest(BaseModel):
    code: str = Field(..., min_length=6, max_length=12)


class Disable2FARequest(BaseModel):
    password: Optional[str] = Field(default=None, max_length=256)
    code: Optional[str] = Field(default=None, max_length=32)


class Login2FARequest(BaseModel):
    mfa_token: str = Field(..., min_length=10, max_length=1024)
    code: str = Field(..., min_length=4, max_length=32)


class PasskeyRegisterVerifyRequest(BaseModel):
    challenge_id: str = Field(..., min_length=8, max_length=256)
    credential: Dict[str, Any]
    name: Optional[str] = Field(default="Passkey", max_length=64)


class PasskeyLoginOptionsRequest(BaseModel):
    username: Optional[str] = None


class PasskeyLoginVerifyRequest(BaseModel):
    challenge_id: str = Field(..., min_length=8, max_length=256)
    credential: Dict[str, Any]


# Helpers
def _get_client_ip(request: Request) -> str:
    return get_trusted_client_ip(request)


def _extract_request_token(request: Request) -> str:
    tok = request.cookies.get(SESSION_COOKIE_NAME)
    if tok:
        return tok
    auth_hdr = request.headers.get("authorization") or ""
    if auth_hdr.startswith("Bearer "):
        return auth_hdr.split(" ", 1)[1].strip()
    return ""


def _parse_device_label(user_agent: str) -> str:
    ua = str(user_agent or "")
    low = ua.lower()
    if "edg/" in low or "edge/" in low:
        browser = "Edge"
    elif "opr/" in low or "opera" in low:
        browser = "Opera"
    elif "chrome/" in low and "chromium" not in low:
        browser = "Chrome"
    elif "firefox/" in low:
        browser = "Firefox"
    elif "safari/" in low and "chrome/" not in low:
        browser = "Safari"
    elif "curl/" in low:
        browser = "curl"
    elif "python" in low or "httpx" in low or "testclient" in low:
        browser = "API / TestClient"
    else:
        browser = "Navegador"

    if "iphone" in low or "ipad" in low or "ios" in low:
        os_name = "iOS"
    elif "android" in low:
        os_name = "Android"
    elif "windows" in low:
        os_name = "Windows"
    elif "mac os" in low or "macintosh" in low:
        os_name = "macOS"
    elif "linux" in low:
        os_name = "Linux"
    else:
        os_name = "Dispositivo"
    return f"{browser} · {os_name}"


def record_login_session(user: Dict[str, Any], token: str, method: str, request: Request) -> None:
    uid = user.get("id")
    if uid is None or not token:
        return
    try:
        db.record_user_session(
            int(uid),
            token,
            method=method,
            ip_address=_get_client_ip(request),
            user_agent=request.headers.get("user-agent", ""),
        )
    except Exception:
        pass


def _get_actor_user_or_401(request: Request) -> Dict[str, Any]:
    actor = rbac_manager.resolve_request_actor(request)
    if actor is None or not actor.get("user"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autorizado. Inicie sesión en el panel.",
        )
    user = actor["user"]
    if user.get("id") is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cuenta de sistema heredada sin registro SQLite.",
        )
    return user


# Perfil propio
@router.put("/api/auth/me", dependencies=[Depends(require_auth)])
async def api_update_my_profile(req: UpdateProfileRequest, request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    display_name = (req.display_name or "").strip()
    email = (req.email or "").strip()
    contact = (req.contact or "").strip()

    if email and not _EMAIL_RE.match(email):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El correo electrónico no tiene un formato válido.",
        )

    updated = db.update_user_profile(
        uid,
        display_name=display_name or str(user.get("username") or ""),
        email=email,
        contact=contact,
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuario no encontrado.")

    activity_manager.log(
        "Seguridad",
        f"Perfil actualizado por '{updated['username']}'",
        str(updated["username"]),
    )
    return {
        "success": True,
        "user": {
            "id": updated["id"],
            "username": updated["username"],
            "display_name": updated["display_name"],
            "email": updated.get("email", ""),
            "contact": updated.get("contact", ""),
            "role_id": updated["role_id"],
            "is_owner": bool(updated["is_owner"]),
        },
    }


# Sesiones activas e historial
@router.get("/api/auth/sessions", dependencies=[Depends(require_auth)])
async def api_list_my_sessions(request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    cur_token = _extract_request_token(request)
    cur_hash = db.hash_session_token(cur_token) if cur_token else ""
    rows = db.list_user_sessions(uid, limit=20)
    sessions = []
    for r in rows:
        sessions.append({
            "id": r["id"],
            "method": r["method"],
            "ip_address": r["ip_address"],
            "device": _parse_device_label(r["user_agent"]),
            "created_at": r["created_at"],
            "last_seen_at": r["last_seen_at"],
            "revoked": bool(r["revoked"]),
            "revoked_at": r["revoked_at"],
            "is_current": bool(cur_hash and r["token_hash"] == cur_hash and not r["revoked"]),
        })
    return {"sessions": sessions}


@router.delete("/api/auth/sessions/{session_id}", dependencies=[Depends(require_auth)])
async def api_revoke_my_session(session_id: int, request: Request, response: Response):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    revoked_hash = db.revoke_user_session(uid, int(session_id))
    if not revoked_hash:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Sesión no encontrada.")

    cur_token = _extract_request_token(request)
    is_current = bool(cur_token and db.hash_session_token(cur_token) == revoked_hash)
    if is_current:
        revoke_session_token(cur_token)
        response.delete_cookie(SESSION_COOKIE_NAME)
    return {"success": True, "id": int(session_id), "was_current": is_current}


@router.post("/api/auth/sessions/revoke-others", dependencies=[Depends(require_auth)])
async def api_revoke_other_sessions(request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    cur_token = _extract_request_token(request)
    count = db.revoke_other_user_sessions(uid, cur_token)
    activity_manager.log(
        "Seguridad",
        f"'{user['username']}' cerró {count} otra(s) sesión(es) activa(s)",
        str(user["username"]),
    )
    return {"success": True, "revoked_count": count}


@router.post("/api/auth/sessions/clear-revoked", dependencies=[Depends(require_auth)])
async def api_clear_revoked_sessions(request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    deleted = db.clear_revoked_user_sessions(uid)
    return {"success": True, "deleted_count": deleted}


# 2FA (TOTP)
@router.get("/api/auth/2fa/status", dependencies=[Depends(require_auth)])
async def api_2fa_status(request: Request):
    user = _get_actor_user_or_401(request)
    mfa = db.get_user_mfa_state(int(user["id"]))
    return {
        "totp_enabled": bool(mfa.get("totp_enabled")),
        "backup_codes_remaining": len(mfa.get("backup_code_hashes") or []),
        "passkeys_count": int(mfa.get("passkeys_count", 0)),
        "webauthn_available": is_webauthn_available(),
    }


@router.post("/api/auth/2fa/setup", dependencies=[Depends(require_auth)])
async def api_2fa_setup(request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    secret = generate_totp_secret()
    store_pending_totp(uid, secret)
    uri = build_otpauth_uri(secret, str(user.get("username") or "admin"))
    qr_svg = build_qr_svg_data_uri(uri)
    return {
        "secret": secret,
        "otpauth_uri": uri,
        "qr_data_uri": qr_svg,
    }


@router.post("/api/auth/2fa/confirm", dependencies=[Depends(require_auth)])
async def api_2fa_confirm(req: Confirm2FARequest, request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    secret = pop_pending_totp(uid)
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No hay una configuración 2FA pendiente o expiró. Inicia de nuevo.",
        )
    ok, matched_step = verify_totp_code(secret, req.code)
    if not ok:
        store_pending_totp(uid, secret)
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El código TOTP de verificación es incorrecto.",
        )
    plain_codes, code_hashes = generate_backup_codes(8)
    db.enable_user_totp(uid, secret, code_hashes)
    db.update_user_totp_last_step(uid, matched_step)
    activity_manager.log(
        "Seguridad",
        f"Usuario '{user['username']}' activó la autenticación 2FA (TOTP)",
        str(user["username"]),
    )
    return {
        "success": True,
        "status": "enabled",
        "backup_codes": plain_codes,
    }


@router.post("/api/auth/2fa/disable", dependencies=[Depends(require_auth)])
async def api_2fa_disable(req: Disable2FARequest, request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    mfa = db.get_user_mfa_state(uid)
    if not mfa.get("totp_enabled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El 2FA ya está desactivado.",
        )

    verified = False
    if req.password and rbac_manager.verify_user_password(uid, req.password):
        verified = True
    if not verified and req.code:
        ok, _ = verify_totp_code(
            mfa.get("totp_secret", ""),
            req.code,
            last_step=int(mfa.get("totp_last_step", 0) or 0),
        )
        if ok:
            verified = True
        else:
            ok_bak, _ = verify_and_consume_backup_code(req.code, mfa.get("backup_code_hashes") or [])
            verified = ok_bak

    if not verified:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Contraseña o código 2FA incorrecto para desactivar 2FA.",
        )

    db.disable_user_totp(uid)
    activity_manager.log(
        "Seguridad",
        f"Usuario '{user['username']}' desactivó la autenticación 2FA (TOTP)",
        str(user["username"]),
    )
    return {"success": True, "status": "disabled"}


# Passkeys (WebAuthn) — Gestión autenticada
@router.get("/api/auth/passkeys", dependencies=[Depends(require_auth)])
async def api_list_passkeys(request: Request):
    user = _get_actor_user_or_401(request)
    rows = db.list_user_passkeys(int(user["id"]))
    safe_rows = [
        {
            "id": r["id"],
            "name": r["name"],
            "credential_id": r["credential_id"],
            "sign_count": r["sign_count"],
            "transports": r["transports"],
            "created_at": r["created_at"],
            "last_used_at": r["last_used_at"],
        }
        for r in rows
    ]
    return {
        "passkeys": safe_rows,
        "webauthn_available": is_webauthn_available(),
    }


@router.post("/api/auth/passkeys/register/options", dependencies=[Depends(require_auth)])
async def api_passkey_register_options(request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    existing = db.list_user_passkeys(uid)
    try:
        challenge_id, options = create_passkey_registration_options(request, user, existing)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return {"challenge_id": challenge_id, "options": options}


@router.post("/api/auth/passkeys/register/verify", dependencies=[Depends(require_auth)])
async def api_passkey_register_verify(req: PasskeyRegisterVerifyRequest, request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    try:
        cred_id, pub_key, sign_count, transports = verify_passkey_registration(
            req.challenge_id, uid, req.credential
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"No se pudo verificar el Passkey: {exc}",
        ) from exc

    try:
        pk = db.add_user_passkey(
            uid,
            cred_id,
            pub_key,
            sign_count,
            req.name or "Passkey",
            transports,
        )
    except sqlite3.IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Este Passkey ya está registrado.",
        ) from exc

    activity_manager.log(
        "Seguridad",
        f"Usuario '{user['username']}' registró Passkey '{pk['name']}'",
        str(user["username"]),
    )
    return {"success": True, "status": "registered", "passkey": pk}


@router.delete("/api/auth/passkeys/{passkey_id}", dependencies=[Depends(require_auth)])
async def api_delete_passkey(passkey_id: int, request: Request):
    user = _get_actor_user_or_401(request)
    uid = int(user["id"])
    if not db.delete_user_passkey(uid, int(passkey_id)):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Passkey no encontrado.")
    activity_manager.log(
        "Seguridad",
        f"Usuario '{user['username']}' eliminó Passkey #{passkey_id}",
        str(user["username"]),
    )
    return {"success": True, "status": "deleted", "id": int(passkey_id)}


# Login 2FA y Login con Passkey (rutas públicas en RbacMiddleware)
@router.post("/api/auth/login/2fa")
async def api_login_2fa(req: Login2FARequest, request: Request, response: Response):
    client_ip = _get_client_ip(request)
    is_allowed, remaining_sec = check_login_rate_limit(client_ip)
    if not is_allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Demasiados intentos fallidos. Reintente en {remaining_sec}s.",
        )

    claims = verify_mfa_challenge_token(req.mfa_token)
    if not claims:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Sesión de verificación 2FA expirada o inválida. Vuelve a iniciar sesión.",
        )

    db_user = db.get_user(int(claims["uid"]))
    if (
        not db_user
        or not db_user.get("is_active")
        or int(db_user.get("token_version", 1)) != int(claims.get("tv", 1))
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario inválido o desactivado.",
        )

    mfa_user_key = f"mfa_uid:{int(db_user['id'])}"
    user_allowed, user_remaining = check_login_rate_limit(mfa_user_key)
    if not user_allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Demasiados intentos fallidos. Reintente en {user_remaining}s.",
        )

    mfa = db.get_user_mfa_state(int(db_user["id"]))
    if not mfa.get("totp_enabled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="El 2FA no está activo para este usuario.",
        )

    ok, matched_step = verify_totp_code(
        mfa.get("totp_secret", ""),
        req.code,
        last_step=int(mfa.get("totp_last_step", 0) or 0),
    )
    if ok:
        db.update_user_totp_last_step(int(db_user["id"]), matched_step)
    else:
        ok_bak, remaining_hashes = verify_and_consume_backup_code(
            req.code, mfa.get("backup_code_hashes") or []
        )
        if not ok_bak:
            lockout_ip = record_failed_login(client_ip)
            lockout_user = record_failed_login(mfa_user_key)
            if lockout_ip > 0 or lockout_user > 0:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Demasiados intentos fallidos. Su IP ha sido bloqueada por 10 minutos.",
                )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Código 2FA o código de recuperación inválido.",
            )
        db.replace_user_backup_codes(int(db_user["id"]), remaining_hashes)

    reset_failed_login(client_ip)
    reset_failed_login(mfa_user_key)
    token = create_session_token(
        str(db_user["username"]),
        user_id=int(db_user["id"]),
        role=str(db_user["role_id"]),
        token_version=int(db_user["token_version"]),
    )
    record_login_session(db_user, token, "2fa", request)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_https_request(request),
        samesite="lax",
        max_age=SESSION_DURATION_SECONDS,
    )
    activity_manager.log(
        "Seguridad",
        f"Inicio de sesión con 2FA correcto para '{db_user['username']}'",
        str(db_user["username"]),
    )
    return {
        "success": True,
        "status": "success",
        "username": db_user["username"],
    }


@router.post("/api/auth/passkeys/login/options")
async def api_passkey_login_options(request: Request, req: Optional[PasskeyLoginOptionsRequest] = None):
    # Usar credenciales descubribles sin exponer allowCredentials por username para evitar enumeración de usuarios.
    try:
        challenge_id, options = create_passkey_login_options(request, None)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    return {"challenge_id": challenge_id, "options": options}


@router.post("/api/auth/passkeys/login/verify")
async def api_passkey_login_verify(req: PasskeyLoginVerifyRequest, request: Request, response: Response):
    client_ip = _get_client_ip(request)
    is_allowed, remaining_sec = check_login_rate_limit(client_ip)
    if not is_allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Demasiados intentos fallidos. Reintente en {remaining_sec}s.",
        )

    cred_id = str(req.credential.get("id") or req.credential.get("rawId") or "").strip().rstrip("=")
    stored_pk = db.get_passkey_by_credential_id(cred_id) if cred_id else None
    if not stored_pk:
        record_failed_login(client_ip)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Passkey no reconocido.")

    db_user = db.get_user(int(stored_pk["user_id"]))
    if not db_user or not db_user.get("is_active"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuario inactivo o no encontrado.")

    try:
        new_sign_count = verify_passkey_login(req.challenge_id, req.credential, stored_pk)
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except Exception as exc:
        lockout = record_failed_login(client_ip)
        if lockout > 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Demasiados intentos fallidos. Su IP ha sido bloqueada por 10 minutos.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Verificación Passkey inválida.",
        ) from exc

    db.update_passkey_usage(stored_pk["credential_id"], new_sign_count)
    reset_failed_login(client_ip)
    token = create_session_token(
        str(db_user["username"]),
        user_id=int(db_user["id"]),
        role=str(db_user["role_id"]),
        token_version=int(db_user["token_version"]),
    )
    record_login_session(db_user, token, "passkey", request)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_https_request(request),
        samesite="lax",
        max_age=SESSION_DURATION_SECONDS,
    )
    activity_manager.log(
        "Seguridad",
        f"Inicio de sesión con Passkey correcto para '{db_user['username']}'",
        str(db_user["username"]),
    )
    return {
        "success": True,
        "status": "success",
        "username": db_user["username"],
    }
