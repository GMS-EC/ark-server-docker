"""MFA (RFC 6238 TOTP + códigos de recuperación) y WebAuthn/Passkeys."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import secrets
import struct
import threading
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, urlparse

from fastapi import Request

from app.config import settings

_CHALLENGE_LOCK = threading.RLock()
_PENDING_TOTP: Dict[int, Tuple[str, float]] = {}
_WEBAUTHN_CHALLENGES: Dict[str, Tuple[Dict[str, Any], float]] = {}
_MAX_CHALLENGES = 500
_CHALLENGE_TTL_SEC = 300.0


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    raw = str(data or "").strip()
    pad = "=" * ((4 - len(raw) % 4) % 4)
    return base64.urlsafe_b64decode(raw + pad)


# RFC 6238 TOTP (100% stdlib)
def generate_totp_secret() -> str:
    """Genera un secreto TOTP Base32 de 160 bits (sin padding)."""
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _normalize_b32(secret: str) -> bytes:
    clean = "".join(str(secret or "").split()).upper().rstrip("=")
    pad = "=" * ((8 - len(clean) % 8) % 8)
    return base64.b32decode(clean + pad, casefold=True)


def totp_at(secret: str, timestamp: Optional[float] = None, period: int = 30, digits: int = 6) -> str:
    ts = time.time() if timestamp is None else float(timestamp)
    counter = int(ts // period)
    key = _normalize_b32(secret)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code_int).zfill(digits)


def verify_totp_code(
    secret: str,
    code: str,
    *,
    last_step: int = 0,
    window: int = 1,
    period: int = 30,
    digits: int = 6,
    now: Optional[float] = None,
) -> Tuple[bool, int]:
    """Verifica un código TOTP con tolerancia +/- window y protección anti-replay (step > last_step)."""
    clean_code = "".join(ch for ch in str(code or "") if ch.isdigit())
    if len(clean_code) != digits or not secret:
        return False, 0
    ts = time.time() if now is None else float(now)
    current_step = int(ts // period)
    for delta in range(-window, window + 1):
        step = current_step + delta
        if step < 0 or step <= int(last_step or 0):
            continue
        expected = totp_at(secret, timestamp=step * period, period=period, digits=digits)
        if hmac.compare_digest(clean_code, expected):
            return True, step
    return False, 0


def build_otpauth_uri(secret: str, username: str, issuer: str = "ARK Server Manager") -> str:
    label = f"{quote(issuer)}:{quote(username or 'admin')}"
    return f"otpauth://totp/{label}?secret={quote(secret)}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def build_qr_svg_data_uri(uri: str) -> str:
    """Genera un QR SVG offline (data URI) usando `segno`."""
    try:
        import segno

        qr = segno.make(uri, error="m")
        buf = io.BytesIO()
        qr.save(buf, kind="svg", scale=5, border=2, dark="#101214", light="#ffffff")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        return f"data:image/svg+xml;base64,{b64}"
    except Exception:
        return ""


# Códigos de recuperación de un solo uso
def _hash_backup_code(code: str) -> str:
    norm = "".join(ch for ch in str(code or "").upper() if ch.isalnum())
    key = str(getattr(settings, "secret_key", "") or "arkmanager-mfa").encode("utf-8")
    return hmac.new(key, norm.encode("utf-8"), hashlib.sha256).hexdigest()


def generate_backup_codes(count: int = 8) -> Tuple[List[str], List[str]]:
    """Genera `count` códigos de recuperación (XXXX-XXXX) y sus hashes HMAC-SHA256."""
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    plain_codes: List[str] = []
    hashes: List[str] = []
    for _ in range(count):
        part1 = "".join(secrets.choice(alphabet) for _ in range(4))
        part2 = "".join(secrets.choice(alphabet) for _ in range(4))
        code = f"{part1}-{part2}"
        plain_codes.append(code)
        hashes.append(_hash_backup_code(code))
    return plain_codes, hashes


def verify_and_consume_backup_code(code: str, stored_hashes: List[str]) -> Tuple[bool, List[str]]:
    if not code or not stored_hashes:
        return False, list(stored_hashes or [])
    candidate = _hash_backup_code(code)
    for idx, stored in enumerate(stored_hashes):
        if hmac.compare_digest(candidate, str(stored)):
            remaining = [h for i, h in enumerate(stored_hashes) if i != idx]
            return True, remaining
    return False, list(stored_hashes)


# Token efímero firmado para el paso 2FA de login
def create_mfa_challenge_token(user: Dict[str, Any], ttl_seconds: int = 300) -> str:
    payload = {
        "uid": int(user["id"]),
        "u": str(user.get("username") or ""),
        "tv": int(user.get("token_version", 1) or 1),
        "exp": int(time.time()) + int(ttl_seconds),
        "nonce": secrets.token_hex(8),
    }
    raw = _b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = hmac.new(
        settings.secret_key.encode("utf-8"),
        f"mfa:{raw}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return f"mfa1.{raw}.{sig}"


def verify_mfa_challenge_token(token: str) -> Optional[Dict[str, Any]]:
    try:
        parts = str(token or "").split(".")
        if len(parts) != 3 or parts[0] != "mfa1":
            return None
        _, raw, sig = parts
        expected = hmac.new(
            settings.secret_key.encode("utf-8"),
            f"mfa:{raw}".encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        payload = json.loads(_b64u_decode(raw).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        return payload
    except Exception:
        return None


# Almacenes efímeros thread-safe
def _prune_stores(now: float) -> None:
    expired_u = [k for k, (_, exp) in _PENDING_TOTP.items() if exp < now]
    for k in expired_u:
        _PENDING_TOTP.pop(k, None)
    expired_c = [k for k, (_, exp) in _WEBAUTHN_CHALLENGES.items() if exp < now]
    for k in expired_c:
        _WEBAUTHN_CHALLENGES.pop(k, None)
    while len(_WEBAUTHN_CHALLENGES) > _MAX_CHALLENGES:
        oldest = next(iter(_WEBAUTHN_CHALLENGES))
        _WEBAUTHN_CHALLENGES.pop(oldest, None)


def store_pending_totp(user_id: int, secret: str) -> None:
    with _CHALLENGE_LOCK:
        now = time.time()
        _prune_stores(now)
        _PENDING_TOTP[int(user_id)] = (secret, now + _CHALLENGE_TTL_SEC)


def pop_pending_totp(user_id: int) -> Optional[str]:
    with _CHALLENGE_LOCK:
        now = time.time()
        _prune_stores(now)
        entry = _PENDING_TOTP.pop(int(user_id), None)
        if not entry or entry[1] < now:
            return None
        return entry[0]


def store_webauthn_challenge(data: Dict[str, Any]) -> str:
    cid = secrets.token_urlsafe(24)
    with _CHALLENGE_LOCK:
        now = time.time()
        _prune_stores(now)
        _WEBAUTHN_CHALLENGES[cid] = (dict(data), now + _CHALLENGE_TTL_SEC)
    return cid


def pop_webauthn_challenge(challenge_id: str) -> Optional[Dict[str, Any]]:
    with _CHALLENGE_LOCK:
        now = time.time()
        _prune_stores(now)
        entry = _WEBAUTHN_CHALLENGES.pop(str(challenge_id or ""), None)
        if not entry or entry[1] < now:
            return None
        return entry[0]


# Helpers perezosos de WebAuthn / Passkeys
def is_webauthn_available() -> bool:
    try:
        import webauthn  # noqa: F401
        return True
    except Exception:
        return False


def resolve_webauthn_rp(request: Request) -> Tuple[str, str]:
    """Resuelve (rp_id, expected_origin) desde cabeceras Host/Forwarded de forma segura."""
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip().lower()
    if proto not in ("http", "https"):
        proto = "http"
    host_hdr = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or "localhost"
    ).split(",")[0].strip()
    origin_hdr = (request.headers.get("origin") or "").strip()
    if origin_hdr:
        parsed_org = urlparse(origin_hdr)
        if parsed_org.scheme in ("http", "https") and parsed_org.netloc.lower() == host_hdr.lower() and parsed_org.hostname:
            return parsed_org.hostname, f"{parsed_org.scheme}://{parsed_org.netloc}"
    parsed = urlparse(f"{proto}://{host_hdr}")
    rp_id = parsed.hostname or "localhost"
    return rp_id, f"{proto}://{host_hdr}"


def create_passkey_registration_options(
    request: Request,
    user: Dict[str, Any],
    existing_passkeys: List[Dict[str, Any]],
) -> Tuple[str, Dict[str, Any]]:
    try:
        from webauthn import generate_registration_options, options_to_json
        from webauthn.helpers.structs import (
            AuthenticatorSelectionCriteria,
            PublicKeyCredentialDescriptor,
            ResidentKeyRequirement,
            UserVerificationRequirement,
        )
    except ImportError as exc:
        raise RuntimeError("La librería 'webauthn' no está instalada en este entorno.") from exc

    rp_id, origin = resolve_webauthn_rp(request)
    exclude = [
        PublicKeyCredentialDescriptor(id=_b64u_decode(pk["credential_id"]))
        for pk in existing_passkeys
        if pk.get("credential_id")
    ]
    opts = generate_registration_options(
        rp_id=rp_id,
        rp_name="ARK Server Manager",
        user_id=str(user["id"]).encode("utf-8"),
        user_name=str(user.get("username") or f"user-{user['id']}"),
        user_display_name=str(user.get("display_name") or user.get("username") or "ARK User"),
        exclude_credentials=exclude,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.PREFERRED,
            user_verification=UserVerificationRequirement.PREFERRED,
        ),
    )
    challenge_id = store_webauthn_challenge({
        "kind": "register",
        "user_id": int(user["id"]),
        "challenge": _b64u_encode(opts.challenge),
        "rp_id": rp_id,
        "origin": origin,
    })
    return challenge_id, json.loads(options_to_json(opts))


def verify_passkey_registration(
    challenge_id: str,
    user_id: int,
    credential: Dict[str, Any],
) -> Tuple[str, str, int, List[str]]:
    try:
        from webauthn import verify_registration_response
    except ImportError as exc:
        raise RuntimeError("La librería 'webauthn' no está instalada en este entorno.") from exc

    ch = pop_webauthn_challenge(challenge_id)
    if not ch or ch.get("kind") != "register" or int(ch.get("user_id", -1)) != int(user_id):
        raise ValueError("Desafío de registro Passkey inválido o expirado.")

    verification = verify_registration_response(
        credential=credential,
        expected_challenge=_b64u_decode(ch["challenge"]),
        expected_rp_id=ch["rp_id"],
        expected_origin=ch["origin"],
        require_user_verification=False,
    )
    cred_id_b64 = _b64u_encode(verification.credential_id)
    pub_key_b64 = _b64u_encode(verification.credential_public_key)
    transports = list((credential.get("response") or {}).get("transports") or [])
    return cred_id_b64, pub_key_b64, int(verification.sign_count or 0), transports


def create_passkey_login_options(
    request: Request,
    allow_passkeys: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[str, Dict[str, Any]]:
    try:
        from webauthn import generate_authentication_options, options_to_json
        from webauthn.helpers.structs import PublicKeyCredentialDescriptor, UserVerificationRequirement
    except ImportError as exc:
        raise RuntimeError("La librería 'webauthn' no está instalada en este entorno.") from exc

    rp_id, origin = resolve_webauthn_rp(request)
    allow_creds = None
    if allow_passkeys:
        allow_creds = [
            PublicKeyCredentialDescriptor(id=_b64u_decode(pk["credential_id"]))
            for pk in allow_passkeys
            if pk.get("credential_id")
        ]
    opts = generate_authentication_options(
        rp_id=rp_id,
        allow_credentials=allow_creds,
        user_verification=UserVerificationRequirement.PREFERRED,
    )
    challenge_id = store_webauthn_challenge({
        "kind": "login",
        "challenge": _b64u_encode(opts.challenge),
        "rp_id": rp_id,
        "origin": origin,
    })
    return challenge_id, json.loads(options_to_json(opts))


def verify_passkey_login(
    challenge_id: str,
    credential: Dict[str, Any],
    stored_passkey: Dict[str, Any],
) -> int:
    try:
        from webauthn import verify_authentication_response
    except ImportError as exc:
        raise RuntimeError("La librería 'webauthn' no está instalada en este entorno.") from exc

    ch = pop_webauthn_challenge(challenge_id)
    if not ch or ch.get("kind") != "login":
        raise ValueError("Desafío de autenticación Passkey inválido o expirado.")

    verification = verify_authentication_response(
        credential=credential,
        expected_challenge=_b64u_decode(ch["challenge"]),
        expected_rp_id=ch["rp_id"],
        expected_origin=ch["origin"],
        credential_public_key=_b64u_decode(stored_passkey["public_key_b64"]),
        credential_current_sign_count=int(stored_passkey.get("sign_count", 0) or 0),
        require_user_verification=False,
    )
    return int(verification.new_sign_count or 0)
