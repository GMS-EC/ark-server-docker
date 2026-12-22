"""RBAC: roles, usuarios, membresías por instancia, PBKDF2-SHA256 y protección anti-lockout."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from app.core.instance_context import is_valid_instance_id

logger = logging.getLogger("arkmanager.rbac")

# Constants & Validation Patterns
USERNAME_PATTERN = re.compile(r"^[a-zA-Z0-9._-]{3,32}$")
ROLE_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")

PASSWORD_HASH_ALGO = "pbkdf2_sha256"
PASSWORD_HASH_ITERATIONS = 260000
PASSWORD_SALT_BYTES = 16
MIN_PASSWORD_LENGTH = 8

WILDCARD_PERMISSION = "*"
LOCKOUT_PROTECTED_PERMISSIONS: Tuple[str, ...] = ("users.manage", "roles.manage")

_UNSET = object()

# Permission Catalog & System Roles
PERMISSION_CATALOG: Tuple[Dict[str, str], ...] = (
    {
        "key": "console",
        "label": "Consola RCON",
        "group": "server",
        "description": "Ver la consola en vivo y enviar comandos RCON al servidor ARK.",
    },
    {
        "key": "power",
        "label": "Control de Energía",
        "group": "server",
        "description": "Iniciar, detener y reiniciar servidores ARK.",
    },
    {
        "key": "players",
        "label": "Jugadores",
        "group": "server",
        "description": "Consultar supervivientes, expulsar, banear y enviar mensajes.",
    },
    {
        "key": "files",
        "label": "Archivos",
        "group": "server",
        "description": "Explorar, editar, subir, comprimir, extraer y descargar archivos.",
    },
    {
        "key": "backups",
        "label": "Respaldos",
        "group": "operations",
        "description": "Crear, descargar, restaurar y eliminar respaldos del mundo.",
    },
    {
        "key": "tasks",
        "label": "Tareas Programadas",
        "group": "operations",
        "description": "Configurar horarios, reinicios automáticos, dino wipe y watchdog.",
    },
    {
        "key": "mods",
        "label": "Mods (Steam Workshop)",
        "group": "server",
        "description": "Añadir, actualizar y quitar mods de Steam Workshop.",
    },
    {
        "key": "settings",
        "label": "Ajustes del Servidor",
        "group": "configuration",
        "description": "Editar GameUserSettings.ini, Game.ini, webhooks y ajustes del panel.",
    },
    {
        "key": "logs",
        "label": "Registros y Diagnóstico",
        "group": "observability",
        "description": "Leer registros de auditoría, logs del servidor y diagnósticos.",
    },
    {
        "key": "cluster",
        "label": "Clúster y Mapas",
        "group": "cluster",
        "description": "Crear, configurar y administrar nodos/mapas del clúster ARK.",
    },
    {
        "key": "users.manage",
        "label": "Gestión de Usuarios",
        "group": "administration",
        "description": "Crear, editar, activar/desactivar y eliminar cuentas de usuario.",
    },
    {
        "key": "roles.manage",
        "label": "Gestión de Roles",
        "group": "administration",
        "description": "Crear, editar y eliminar roles personalizados.",
    },
    {
        "key": "system.backup",
        "label": "Respaldo de Base de Datos",
        "group": "administration",
        "description": "Descargar respaldo completo de la base de datos SQLite del panel (arkmanager.db).",
    },
)

VALID_PERMISSION_KEYS: Set[str] = {item["key"] for item in PERMISSION_CATALOG}

# Nota de diseño de seguridad:
# - 'owner' posee el comodín reservado ["*"] y es inmutable.
# - 'admin' incluye los 12 permisos operativos y administrativos pero excluye
#   'system.backup' por coherencia de seguridad, ya que la descarga directa de
#   arkmanager.db contiene hashes de contraseñas y secretos cifrados del panel,
#   quedando reservada por defecto a 'owner'.
SYSTEM_ROLES: Dict[str, Dict[str, Any]] = {
    "owner": {
        "id": "owner",
        "name": "Owner",
        "description": "Propietario con control total del panel y respaldo de base de datos.",
        "permissions": [WILDCARD_PERMISSION],
        "is_system": True,
    },
    "admin": {
        "id": "admin",
        "name": "Admin",
        "description": "Administrador completo de servidores, clúster, usuarios y roles (sin descarga directa de arkmanager.db).",
        "permissions": [
            "console",
            "power",
            "players",
            "files",
            "backups",
            "tasks",
            "mods",
            "settings",
            "logs",
            "cluster",
            "users.manage",
            "roles.manage",
        ],
        "is_system": True,
    },
    "operator": {
        "id": "operator",
        "name": "Operator",
        "description": "Operador de servidor con acceso a consola, energía, jugadores, archivos, respaldos, tareas, mods y logs.",
        "permissions": [
            "console",
            "power",
            "players",
            "files",
            "backups",
            "tasks",
            "mods",
            "logs",
        ],
        "is_system": True,
    },
    "moderator": {
        "id": "moderator",
        "name": "Moderator",
        "description": "Moderador con acceso a consola, jugadores y lectura de logs.",
        "permissions": [
            "console",
            "players",
            "logs",
        ],
        "is_system": True,
    },
    "viewer": {
        "id": "viewer",
        "name": "Viewer",
        "description": "Acceso de solo lectura operativa básica (registros y diagnóstico).",
        "permissions": [
            "logs",
        ],
        "is_system": True,
    },
}


# Exceptions
class RBACError(ValueError):
    """Error base para validaciones y reglas de negocio RBAC."""


class AntiLockoutError(RBACError):
    """Se lanza al intentar dejar al sistema sin ningún usuario owner activo."""


# Helpers: Time, Validation, Password Hashing, Sanitization
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_username(username: Any) -> str:
    """Valida y normaliza a minúsculas un nombre de usuario (^[a-zA-Z0-9._-]{3,32}$)."""
    if not isinstance(username, str):
        raise RBACError("El nombre de usuario debe ser una cadena de texto.")
    cleaned = username.strip()
    if not USERNAME_PATTERN.fullmatch(cleaned):
        raise RBACError(
            "Nombre de usuario inválido. Debe tener entre 3 y 32 caracteres y solo usar letras, números, '.', '_' o '-'."
        )
    return cleaned.lower()


def validate_scope_instance_id(instance_id: Any) -> str:
    """Valida que el alcance sea '*' o un instance_id válido según instance_context.py."""
    if not isinstance(instance_id, str):
        raise RBACError(f"instance_id inválido: {instance_id!r}")
    cleaned = instance_id.strip()
    if cleaned == "*":
        return "*"
    if not is_valid_instance_id(cleaned):
        raise RBACError(
            f"instance_id inválido: {instance_id!r}. Debe ser '*' o cumplir ^[a-zA-Z0-9_-]{{1,64}}$."
        )
    return cleaned


def validate_permissions(
    permissions: Iterable[str],
    *,
    allow_wildcard: bool = False,
) -> List[str]:
    """Valida y deduplica una lista de permisos preservando el orden."""
    if permissions is None or isinstance(permissions, (str, bytes)):
        raise RBACError("Los permisos deben proporcionarse como una lista de claves.")
    out: List[str] = []
    seen: Set[str] = set()
    for raw in permissions:
        if not isinstance(raw, str):
            raise RBACError(f"Permiso inválido: {raw!r}")
        key = raw.strip()
        if key == WILDCARD_PERMISSION:
            if not allow_wildcard:
                raise RBACError("El permiso comodín '*' está reservado exclusivamente para el rol 'owner'.")
        elif key not in VALID_PERMISSION_KEYS:
            raise RBACError(f"Permiso desconocido: '{key}'.")
        if key not in seen:
            seen.add(key)
            out.append(key)
    return out


def _slugify_role_id(name: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "_", name.strip().lower()).strip("_-")
    if len(slug) < 2:
        slug = f"role_{secrets.token_hex(3)}"
    return slug[:32]


def validate_role_id(role_id: Any) -> str:
    if not isinstance(role_id, str):
        raise RBACError("El identificador de rol debe ser texto.")
    cleaned = role_id.strip().lower()
    if not ROLE_ID_PATTERN.fullmatch(cleaned):
        raise RBACError(
            "ID de rol inválido. Debe iniciar con letra o número y contener entre 2 y 32 caracteres [a-z0-9_-]."
        )
    return cleaned


def hash_password(password: str, *, validate_length: bool = True) -> str:
    """
    Genera un hash PBKDF2-HMAC-SHA256 con salt aleatorio de 16 bytes usando solo stdlib:
      pbkdf2_sha256$260000$<salt_hex>$<dk_hex>
    """
    if not isinstance(password, str) or not password:
        raise RBACError("La contraseña no puede estar vacía.")
    if validate_length and len(password) < MIN_PASSWORD_LENGTH:
        raise RBACError(f"La contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.")
    salt = secrets.token_bytes(PASSWORD_SALT_BYTES)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PASSWORD_HASH_ITERATIONS,
    )
    return f"{PASSWORD_HASH_ALGO}${PASSWORD_HASH_ITERATIONS}${salt.hex()}${dk.hex()}"


def verify_password(password: str, password_hash: str) -> bool:
    """Verifica una contraseña en texto plano contra un hash pbkdf2_sha256 usando compare_digest."""
    if not isinstance(password, str) or not isinstance(password_hash, str):
        return False
    if not password or not password_hash:
        return False
    try:
        parts = password_hash.split("$")
        if len(parts) != 4:
            return False
        algo, iter_str, salt_hex, dk_hex = parts
        if algo != PASSWORD_HASH_ALGO:
            return False
        iterations = int(iter_str)
        if iterations <= 0:
            return False
        salt = bytes.fromhex(salt_hex)
        expected_dk = bytes.fromhex(dk_hex)
        computed_dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt,
            iterations,
        )
        return hmac.compare_digest(computed_dk, expected_dk)
    except Exception:
        return False


_SENSITIVE_USER_FIELDS = frozenset({
    "password_hash",
    "totp_secret_enc",
    "backup_codes_json",
    "totp_last_step",
})


def sanitize_user(user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Devuelve una copia del usuario garantizando que nunca incluya secretos ni hashes."""
    if user is None:
        return None
    sanitized = {k: v for k, v in user.items() if k not in _SENSITIVE_USER_FIELDS}
    return sanitized


def _normalize_instances_input(
    instances: Union[str, Iterable[str], None],
    *,
    default_scope: List[str],
) -> List[str]:
    if instances is None:
        raw_list = list(default_scope)
    elif isinstance(instances, str):
        raw_list = [instances]
    else:
        raw_list = list(instances)

    normalized: List[str] = []
    seen: Set[str] = set()
    for item in raw_list:
        iid = validate_scope_instance_id(item)
        if iid not in seen:
            seen.add(iid)
            normalized.append(iid)

    if "*" in seen:
        return ["*"]
    return normalized


# RBAC Manager
class RBACManager:
    """Gestor de roles, usuarios, membresías por instancia y resolución de permisos."""

    def __init__(self, db_instance: Optional[Any] = None) -> None:
        self._db_override = db_instance

    def _get_db(self, *, require_ready: bool = False) -> Optional[Any]:
        """Importa `db` de forma diferida para no crear `data/.ark_state/` al importar el módulo."""
        if self._db_override is not None:
            db_obj = self._db_override
        else:
            from app.core.database import db as db_obj

        if require_ready and not (db_obj._initialized or db_obj.db_path.exists()):
            return None
        return db_obj

    def _attach_user_details(self, db_obj: Any, user: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        safe = sanitize_user(user)
        if safe is None:
            return None
        members = db_obj.list_instance_members(user_id=safe["id"])
        role = db_obj.get_role(safe["role_id"])
        safe["role_name"] = role["name"] if role else safe["role_id"]
        safe["instances"] = ["*"] if safe["is_owner"] else [m["instance_id"] for m in members]
        safe["memberships"] = members
        return safe

    def _check_not_last_active_owner(
        self,
        db_obj: Any,
        user: Dict[str, Any],
        *,
        action_desc: str,
    ) -> None:
        if user.get("is_owner") and user.get("is_active"):
            if db_obj.count_active_owners() <= 1:
                raise AntiLockoutError(
                    f"Operación bloqueada (anti-lockout): no se puede {action_desc} al último usuario owner activo."
                )

    # Bootstrap
    def bootstrap_defaults(self, settings_obj: Any = None) -> Dict[str, Any]:
        """
        Bootstrap idempotente:
        1. Asegura que existan los 5 roles integrados del sistema.
        2. Crea el usuario `owner` inicial SOLO si la tabla `users` está vacía.
           Nunca sobrescribe la contraseña ni los datos de un `owner` existente.
        """
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        if settings_obj is None:
            from app.config import settings as settings_obj

        roles_created: List[str] = []
        for role_id, spec in SYSTEM_ROLES.items():
            existing = db_obj.get_role(role_id)
            if existing is None:
                db_obj.create_role(
                    role_id=spec["id"],
                    name=spec["name"],
                    permissions=spec["permissions"],
                    description=spec["description"],
                    is_system=True,
                )
                roles_created.append(role_id)

        owner_created = False
        owner_synced = False
        owner_user: Optional[Dict[str, Any]] = None

        raw_user = (
            getattr(settings_obj, "panel_user", None)
            or getattr(settings_obj, "admin_user", None)
            or "admin"
        )
        raw_pass = getattr(settings_obj, "panel_password", None)
        if raw_pass is None:
            raw_pass = getattr(settings_obj, "admin_password", None)

        try:
            env_username = validate_username(str(raw_user))
        except RBACError:
            logger.warning(
                "[RBAC] Usuario inicial '%s' no cumple el patrón seguro; usando 'admin' como owner inicial.",
                raw_user,
            )
            env_username = "admin"

        env_pass_str = str(raw_pass or "")
        env_sig = (
            hashlib.sha256(f"env-owner:v1:{env_username}:{env_pass_str}".encode("utf-8")).hexdigest()
            if env_pass_str
            else ""
        )

        if db_obj.count_users() == 0:
            effective_pass = env_pass_str or "adminpassword"
            pw_hash = hash_password(effective_pass, validate_length=False)
            created = db_obj.create_user(
                username=env_username,
                password_hash=pw_hash,
                role_id="owner",
                display_name="Owner",
                is_owner=True,
                is_active=True,
            )
            db_obj.upsert_instance_member(
                user_id=created["id"],
                instance_id="*",
                role_id="owner",
                permissions_override=None,
            )
            if env_sig:
                db_obj.set_meta("rbac_last_env_owner_sig", env_sig)
            owner_created = True
            owner_user = self._attach_user_details(db_obj, created)
        elif env_sig:
            # Sincronización de emergencia: si PANEL_USER o PANEL_PASSWORD cambian respecto a la última
            # firma aplicada desde entorno, actualiza el owner y revoca sesiones anteriores.
            # En reinicios normales sin cambios en .env, respeta contraseñas cambiadas desde la web.
            last_sig = db_obj.get_meta("rbac_last_env_owner_sig", "")
            if last_sig != env_sig:
                all_users = db_obj.list_users()
                target_owner = db_obj.get_user_by_username(env_username)
                if target_owner is None or not target_owner.get("is_owner"):
                    owners = [u for u in all_users if u.get("is_owner")]
                    owners.sort(key=lambda u: (0 if u.get("is_active") else 1, int(u["id"])))
                    target_owner = owners[0] if owners else None

                if target_owner is not None:
                    new_username = None
                    if str(target_owner["username"]).lower() != env_username:
                        existing_other = db_obj.get_user_by_username(env_username)
                        if existing_other is None or int(existing_other["id"]) == int(target_owner["id"]):
                            new_username = env_username

                    needs_pw_update = not verify_password(env_pass_str, str(target_owner.get("password_hash") or ""))
                    if needs_pw_update or new_username is not None or not target_owner.get("is_active"):
                        updated = db_obj.update_user(
                            int(target_owner["id"]),
                            username=new_username,
                            is_active=True,
                            password_hash=hash_password(env_pass_str, validate_length=False) if needs_pw_update else None,
                            increment_token_version=bool(needs_pw_update or new_username is not None),
                        )
                        owner_synced = True
                        owner_user = self._attach_user_details(db_obj, updated) if updated else None
                        logger.info(
                            "[RBAC] Credenciales de owner '%s' sincronizadas desde variables de entorno (cambio detectado en PANEL_USER/PANEL_PASSWORD).",
                            (updated or target_owner)["username"],
                        )
                db_obj.set_meta("rbac_last_env_owner_sig", env_sig)

        return {
            "roles_created": roles_created,
            "owner_created": owner_created,
            "owner_synced": owner_synced,
            "owner": owner_user,
        }

    # Authentication
    def authenticate_user(self, username: str, password: str) -> Optional[Dict[str, Any]]:
        """Valida credenciales contra SQLite (`is_active == 1`), actualiza `last_login_at` y devuelve usuario sanitizado."""
        if not isinstance(username, str) or not isinstance(password, str):
            return None
        cleaned_user = username.strip().lower()
        if not cleaned_user or not password:
            return None

        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return None

        user = db_obj.get_user_by_username(cleaned_user)
        if not user or not user.get("is_active"):
            return None

        if not verify_password(password, str(user.get("password_hash") or "")):
            return None

        updated = db_obj.update_user(user["id"], last_login_at=_now_iso())
        return self._attach_user_details(db_obj, updated or user)

    # Roles CRUD
    def list_roles(self) -> List[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []
        return db_obj.list_roles()

    def get_role(self, role_id: str) -> Optional[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return None
        return db_obj.get_role(role_id)

    def create_role(
        self,
        name: str,
        permissions: Iterable[str],
        description: str = "",
        role_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if not isinstance(name, str) or not name.strip():
            raise RBACError("El nombre del rol es obligatorio.")
        clean_name = name.strip()
        rid = validate_role_id(role_id) if role_id is not None else validate_role_id(_slugify_role_id(clean_name))
        if rid in SYSTEM_ROLES:
            raise RBACError(f"El identificador de rol '{rid}' está reservado para un rol del sistema.")
        validated_perms = validate_permissions(permissions, allow_wildcard=False)

        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None
        if db_obj.get_role(rid) is not None:
            raise RBACError(f"Ya existe un rol con ID '{rid}'.")
        if db_obj.get_role_by_name(clean_name) is not None:
            raise RBACError(f"Ya existe un rol con el nombre '{clean_name}'.")

        return db_obj.create_role(
            role_id=rid,
            name=clean_name,
            permissions=validated_perms,
            description=str(description or "").strip(),
            is_system=False,
        )

    def update_role(
        self,
        role_id: str,
        *,
        name: Optional[str] = None,
        description: Optional[str] = None,
        permissions: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        existing = db_obj.get_role(role_id)
        if existing is None:
            raise RBACError(f"Rol no encontrado: '{role_id}'.")
        if existing.get("is_system"):
            raise RBACError(f"El rol del sistema '{existing['id']}' está protegido y no se puede modificar.")

        clean_name: Optional[str] = None
        if name is not None:
            clean_name = str(name).strip()
            if not clean_name:
                raise RBACError("El nombre del rol no puede estar vacío.")
            dup = db_obj.get_role_by_name(clean_name)
            if dup is not None and dup["id"] != existing["id"]:
                raise RBACError(f"Ya existe otro rol con el nombre '{clean_name}'.")

        validated_perms: Optional[List[str]] = None
        if permissions is not None:
            validated_perms = validate_permissions(permissions, allow_wildcard=False)

        updated = db_obj.update_role(
            existing["id"],
            name=clean_name,
            description=str(description).strip() if description is not None else None,
            permissions=validated_perms,
        )
        assert updated is not None
        return updated

    def delete_role(self, role_id: str) -> bool:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        existing = db_obj.get_role(role_id)
        if existing is None:
            raise RBACError(f"Rol no encontrado: '{role_id}'.")
        if existing.get("is_system"):
            raise RBACError(f"El rol del sistema '{existing['id']}' no se puede eliminar.")
        refs = db_obj.count_role_references(existing["id"])
        if refs > 0:
            raise RBACError(
                f"No se puede eliminar el rol '{existing['id']}' porque tiene {refs} usuario(s)/membresía(s) asignados."
            )
        return db_obj.delete_role(existing["id"])

    # Users CRUD
    def list_users(self) -> List[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []
        return [
            self._attach_user_details(db_obj, u)
            for u in db_obj.list_users()
            if u is not None
        ]  # type: ignore[misc]

    def get_user(self, user_id: int) -> Optional[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return None
        return self._attach_user_details(db_obj, db_obj.get_user(user_id))

    def get_user_by_username(self, username: str) -> Optional[Dict[str, Any]]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return None
        return self._attach_user_details(db_obj, db_obj.get_user_by_username(username))

    def create_user(
        self,
        username: str,
        password: str,
        role_id: str,
        *,
        display_name: str = "",
        is_owner: bool = False,
        is_active: bool = True,
        instances: Union[str, Iterable[str], None] = None,
        permissions_override: Optional[Iterable[str]] = None,
    ) -> Dict[str, Any]:
        norm_username = validate_username(username)
        pw_hash = hash_password(password, validate_length=True)

        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        if db_obj.get_user_by_username(norm_username) is not None:
            raise RBACError(f"El usuario '{norm_username}' ya existe.")

        target_role_id = str(role_id).strip().lower()
        role = db_obj.get_role(target_role_id)
        if role is None:
            raise RBACError(f"Rol no encontrado: '{role_id}'.")

        effective_is_owner = bool(is_owner or target_role_id == "owner")
        if effective_is_owner:
            target_role_id = "owner"
            validated_override: Optional[List[str]] = None
            scope_list = ["*"]
        else:
            validated_override = (
                validate_permissions(permissions_override, allow_wildcard=False)
                if permissions_override is not None
                else None
            )
            scope_list = _normalize_instances_input(instances, default_scope=["main"])

        created = db_obj.create_user(
            username=norm_username,
            password_hash=pw_hash,
            role_id=target_role_id,
            display_name=str(display_name or norm_username).strip(),
            is_owner=effective_is_owner,
            is_active=bool(is_active),
        )

        members_payload = [
            {
                "instance_id": iid,
                "role_id": target_role_id,
                "permissions_override": validated_override,
            }
            for iid in scope_list
        ]
        db_obj.replace_user_instance_members(created["id"], members_payload)
        result = self._attach_user_details(db_obj, created)
        assert result is not None
        return result

    def update_user(
        self,
        user_id: int,
        *,
        display_name: Optional[str] = None,
        role_id: Optional[str] = None,
        is_owner: Optional[bool] = None,
        is_active: Optional[bool] = None,
        instances: Union[str, Iterable[str], None] = None,
        permissions_override: Any = _UNSET,
    ) -> Dict[str, Any]:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        existing = db_obj.get_user(user_id)
        if existing is None:
            raise RBACError(f"Usuario no encontrado: {user_id}.")

        new_is_owner = existing["is_owner"] if is_owner is None else bool(is_owner)
        new_is_active = existing["is_active"] if is_active is None else bool(is_active)
        new_role_id = existing["role_id"] if role_id is None else str(role_id).strip().lower()

        if role_id is not None:
            role_obj = db_obj.get_role(new_role_id)
            if role_obj is None:
                raise RBACError(f"Rol no encontrado: '{role_id}'.")
            if new_role_id == "owner" and is_owner is None:
                new_is_owner = True
            elif existing["is_owner"] and new_role_id != "owner" and is_owner is None:
                new_is_owner = False

        # Anti-lockout checks for the last active owner
        if existing["is_owner"] and existing["is_active"]:
            if not new_is_active:
                self._check_not_last_active_owner(db_obj, existing, action_desc="desactivar")
            if not new_is_owner or new_role_id != "owner":
                self._check_not_last_active_owner(
                    db_obj, existing, action_desc="quitar privilegios de owner"
                )
            if permissions_override is not _UNSET and permissions_override is not None:
                override_set = set(validate_permissions(permissions_override, allow_wildcard=True))
                if WILDCARD_PERMISSION not in override_set and not all(
                    p in override_set for p in LOCKOUT_PROTECTED_PERMISSIONS
                ):
                    self._check_not_last_active_owner(
                        db_obj,
                        existing,
                        action_desc="quitar 'users.manage' o 'roles.manage'",
                    )

        if new_is_owner:
            new_role_id = "owner"

        should_bump_tv = existing["is_active"] and not new_is_active

        updated = db_obj.update_user(
            user_id,
            display_name=str(display_name).strip() if display_name is not None else None,
            role_id=new_role_id,
            is_owner=new_is_owner,
            is_active=new_is_active,
            increment_token_version=should_bump_tv,
        )
        assert updated is not None

        # Update instance memberships if instances, permissions_override, or role changed
        if instances is not None or permissions_override is not _UNSET or role_id is not None:
            current_members = db_obj.list_instance_members(user_id=user_id)
            if new_is_owner:
                scope_list = ["*"]
                validated_override = None
            else:
                if instances is not None:
                    scope_list = _normalize_instances_input(instances, default_scope=["main"])
                else:
                    scope_list = [m["instance_id"] for m in current_members] or ["main"]

                if permissions_override is _UNSET:
                    # Preserve existing override if all existing memberships shared one
                    existing_override = current_members[0]["permissions_override"] if current_members else None
                    validated_override = existing_override
                elif permissions_override is None:
                    validated_override = None
                else:
                    validated_override = validate_permissions(permissions_override, allow_wildcard=False)

            members_payload = [
                {
                    "instance_id": iid,
                    "role_id": new_role_id,
                    "permissions_override": validated_override,
                }
                for iid in scope_list
            ]
            db_obj.replace_user_instance_members(user_id, members_payload)

        result = self._attach_user_details(db_obj, updated)
        assert result is not None
        return result

    def set_user_active(self, user_id: int, is_active: bool) -> Dict[str, Any]:
        return self.update_user(user_id, is_active=bool(is_active))

    def change_user_password(self, user_id: int, new_password: str) -> Dict[str, Any]:
        pw_hash = hash_password(new_password, validate_length=True)
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        existing = db_obj.get_user(user_id)
        if existing is None:
            raise RBACError(f"Usuario no encontrado: {user_id}.")

        updated = db_obj.update_user(
            user_id,
            password_hash=pw_hash,
            increment_token_version=True,
        )
        assert updated is not None
        result = self._attach_user_details(db_obj, updated)
        assert result is not None
        return result

    def delete_user(self, user_id: int) -> bool:
        db_obj = self._get_db(require_ready=False)
        assert db_obj is not None

        existing = db_obj.get_user(user_id)
        if existing is None:
            raise RBACError(f"Usuario no encontrado: {user_id}.")

        self._check_not_last_active_owner(db_obj, existing, action_desc="eliminar")
        return db_obj.delete_user(user_id)

    # Permission Resolution
    def get_effective_permissions(
        self,
        user_id: int,
        instance_id: str = "main",
    ) -> Set[str]:
        """
        Resuelve el conjunto efectivo de permisos de `user_id` para `instance_id`:
        - Usuario inexistente o inactivo -> set().
        - `owner` -> {"*"}.
        - Membresía exacta para `instance_id` o comodín "*":
            - Si `permissions_override` no es None, usa esos permisos.
            - Si es None, hereda los permisos de `member.role_id` o `user.role_id`.
        - Sin membresía para `instance_id` ni "*" -> set().
        """
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return set()

        user = db_obj.get_user(user_id)
        if not user or not user.get("is_active"):
            return set()

        if user.get("is_owner"):
            return {WILDCARD_PERMISSION}

        try:
            clean_iid = validate_scope_instance_id(instance_id)
        except RBACError:
            return set()

        member = db_obj.get_instance_member(user_id, clean_iid)
        if member is None and clean_iid != "*":
            member = db_obj.get_instance_member(user_id, "*")
        if member is None:
            return set()

        override = member.get("permissions_override")
        if override is not None:
            return {p for p in override if p in VALID_PERMISSION_KEYS}

        eff_role_id = member.get("role_id") or user.get("role_id")
        if not eff_role_id:
            return set()
        role = db_obj.get_role(eff_role_id)
        if not role:
            return set()
        return {p for p in role.get("permissions", []) if p in VALID_PERMISSION_KEYS or p == WILDCARD_PERMISSION}

    def has_permission(
        self,
        user_id: int,
        permission: str,
        instance_id: str = "main",
    ) -> bool:
        perms = self.get_effective_permissions(user_id, instance_id=instance_id)
        if WILDCARD_PERMISSION in perms:
            return True
        return str(permission).strip() in perms

    def get_accessible_instances(self, user_id: int) -> List[str]:
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []

        user = db_obj.get_user(user_id)
        if not user or not user.get("is_active"):
            return []

        if user.get("is_owner"):
            return ["*"]

        members = db_obj.list_instance_members(user_id=user_id)
        if not members:
            return []
        if any(m["instance_id"] == "*" for m in members):
            return ["*"]
        return sorted({m["instance_id"] for m in members})

    # Helpers HTTP/WebSocket y anti-escalada
    def has_users(self) -> bool:
        """Indica si existen usuarios sembrados en la tabla `users` de SQLite."""
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return False
        try:
            return db_obj.count_users() > 0
        except Exception:
            return False

    def verify_user_password(self, user_id: int, password: str) -> bool:
        """Verifica la contraseña actual de un usuario sin exponer `password_hash`."""
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return False
        user = db_obj.get_user(int(user_id))
        if not user or not user.get("is_active"):
            return False
        return verify_password(password, str(user.get("password_hash") or ""))

    def list_roles_with_counts(self) -> List[Dict[str, Any]]:
        """Lista todos los roles incluyendo el conteo de usuarios asignados (`user_count`)."""
        db_obj = self._get_db(require_ready=True)
        if db_obj is None:
            return []
        roles = db_obj.list_roles()
        users = db_obj.list_users()
        members = db_obj.list_instance_members()

        users_by_role: Dict[str, Set[int]] = {}
        for u in users:
            rid = str(u.get("role_id") or "")
            if rid:
                users_by_role.setdefault(rid, set()).add(int(u["id"]))
        for m in members:
            rid = str(m.get("role_id") or "")
            if rid:
                users_by_role.setdefault(rid, set()).add(int(m["user_id"]))

        out: List[Dict[str, Any]] = []
        for role in roles:
            item = dict(role)
            item["user_count"] = len(users_by_role.get(str(role["id"]), set()))
            out.append(item)
        return out

    def resolve_session_actor(self, token: Optional[str]) -> Optional[Dict[str, Any]]:
        """Resuelve el actor autenticado desde un token de sesión (v2 o legado)."""
        if not token or not str(token).strip():
            return None

        from app.core.security import get_session_payload

        payload = get_session_payload(str(token).strip())
        if payload is None:
            return None

        uid = payload.get("uid")
        if uid is not None:
            user = self.get_user(int(uid))
            if not user or not user.get("is_active"):
                return None
            return {
                "authenticated": True,
                "legacy_full_access": False,
                "user": user,
                "payload": payload,
            }

        # Token legado sin `uid` cuando SQLite tiene 0 usuarios (compatibilidad de tests sin lifespan)
        if not self.has_users():
            username = str(payload.get("username") or "admin")
            return {
                "authenticated": True,
                "legacy_full_access": True,
                "user": {
                    "id": 0,
                    "username": username,
                    "display_name": username,
                    "role_id": "owner",
                    "role_name": "Owner",
                    "is_owner": True,
                    "is_active": True,
                    "token_version": 1,
                    "instances": ["*"],
                    "memberships": [],
                },
                "payload": payload,
            }

        return None

    def extract_token_from_request(self, request: Any) -> Optional[str]:
        """Extrae el token de sesión de cookie `ark_session` o cabecera `Authorization: Bearer`."""
        from app.core.security import SESSION_COOKIE_NAME

        token = request.cookies.get(SESSION_COOKIE_NAME)
        if not token:
            auth_header = request.headers.get("Authorization") or ""
            if auth_header.startswith("Bearer "):
                token = auth_header.split(" ", 1)[1].strip()
        return token or None

    def resolve_request_actor(self, request: Any) -> Optional[Dict[str, Any]]:
        """Resuelve el actor autenticado a partir de un `Request` de FastAPI/Starlette.

        Reutiliza `request.state.rbac_actor` (caché estrictamente por petición establecido por
        `RbacMiddleware`) para evitar consultas redundantes a SQLite durante la misma petición.
        """
        state = getattr(request, "state", None)
        if state is not None:
            cached_actor = getattr(state, "rbac_actor", None)
            if isinstance(cached_actor, dict) and cached_actor.get("authenticated"):
                return cached_actor

        token = self.extract_token_from_request(request)
        actor = self.resolve_session_actor(token)
        if actor is not None:
            if state is not None:
                try:
                    state.rbac_actor = actor
                except Exception:
                    pass
            return actor

        from app.core.security import is_auth_bypassed

        if is_auth_bypassed() and not self.has_users():
            legacy_actor = {
                "authenticated": True,
                "legacy_full_access": True,
                "user": {
                    "id": 0,
                    "username": str(getattr(settings, "admin_user", "admin") or "admin"),
                    "display_name": "Admin",
                    "role_id": "owner",
                    "role_name": "Owner",
                    "is_owner": True,
                    "is_active": True,
                    "token_version": 1,
                    "instances": ["*"],
                    "memberships": [],
                },
                "payload": {"username": "admin", "legacy": True},
            }
            if state is not None:
                try:
                    state.rbac_actor = legacy_actor
                except Exception:
                    pass
            return legacy_actor
        return None

    def has_instance_access(self, user_id: int, instance_id: str) -> bool:
        """Comprueba si el usuario tiene acceso (membresía o owner/'*') a `instance_id`."""
        accessible = self.get_accessible_instances(user_id)
        if not accessible:
            return False
        if WILDCARD_PERMISSION in accessible:
            return True
        return str(instance_id).strip() in accessible

    def check_grant_permissions_allowed(
        self,
        actor: Dict[str, Any],
        permissions: Iterable[str],
        instance_id: str = "main",
    ) -> Tuple[bool, str]:
        """Regla anti-escalada: un no-owner no puede otorgar '*' ni permisos que no posea."""
        if actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"):
            return True, ""

        actor_id = int(actor["user"]["id"])
        actor_perms = self.get_effective_permissions(actor_id, instance_id=instance_id)
        if WILDCARD_PERMISSION in actor_perms:
            return True, ""

        for raw in permissions:
            key = str(raw).strip()
            if key == WILDCARD_PERMISSION:
                return False, "Solo un usuario owner puede otorgar el permiso comodín '*'."
            if key not in actor_perms:
                return (
                    False,
                    f"Escalada denegada: no posees el permiso '{key}' para otorgarlo.",
                )
        return True, ""

    def check_grant_instances_allowed(
        self,
        actor: Dict[str, Any],
        instances: Union[str, Iterable[str]],
    ) -> Tuple[bool, str]:
        """Regla anti-escalada: un no-owner no puede otorgar instancias fuera de su propio alcance."""
        if actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"):
            return True, ""

        actor_id = int(actor["user"]["id"])
        actor_instances = self.get_accessible_instances(actor_id)
        if WILDCARD_PERMISSION in actor_instances:
            return True, ""

        target_list = [instances] if isinstance(instances, str) else list(instances)
        actor_set = set(actor_instances)
        for iid in target_list:
            clean = str(iid).strip()
            if clean == WILDCARD_PERMISSION or clean not in actor_set:
                return (
                    False,
                    f"Escalada denegada: no tienes acceso a la instancia '{clean}'.",
                )
        return True, ""


# Singleton por defecto (no toca el disco ni crea data/.ark_state/ al importarse)
rbac_manager = RBACManager()


# Module-level Convenience Functions
def bootstrap_defaults(settings_obj: Any = None) -> Dict[str, Any]:
    return rbac_manager.bootstrap_defaults(settings_obj=settings_obj)


def authenticate_user(username: str, password: str) -> Optional[Dict[str, Any]]:
    return rbac_manager.authenticate_user(username, password)


def get_effective_permissions(user_id: int, instance_id: str = "main") -> Set[str]:
    return rbac_manager.get_effective_permissions(user_id, instance_id=instance_id)


def has_permission(user_id: int, permission: str, instance_id: str = "main") -> bool:
    return rbac_manager.has_permission(user_id, permission, instance_id=instance_id)


def get_accessible_instances(user_id: int) -> List[str]:
    return rbac_manager.get_accessible_instances(user_id)
