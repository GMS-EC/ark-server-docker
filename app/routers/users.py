"""Router de usuarios, roles y permisos."""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.core.activity_manager import activity_manager
from app.core.instance_context import get_current_instance_id
from app.core.rbac_manager import (
    AntiLockoutError,
    PERMISSION_CATALOG,
    RBACError,
    SYSTEM_ROLES,
    WILDCARD_PERMISSION,
    rbac_manager,
    sanitize_user,
)
from app.core.security import require_auth, revoke_user_sessions

router = APIRouter(
    tags=["rbac"],
    dependencies=[Depends(require_auth)],
)


# Pydantic Request Models
class RoleCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=64)
    permissions: List[str] = Field(default_factory=list)
    description: str = Field(default="", max_length=256)
    id: Optional[str] = Field(default=None, max_length=32)


class RoleUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    description: Optional[str] = Field(default=None, max_length=256)
    permissions: Optional[List[str]] = None


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=32)
    password: str = Field(..., min_length=1, max_length=256)
    role_id: str = Field(..., min_length=1, max_length=32)
    display_name: str = Field(default="", max_length=64)
    is_owner: bool = False
    is_active: bool = True
    instances: Union[str, List[str], None] = None
    permissions_override: Optional[List[str]] = None


class UserUpdateRequest(BaseModel):
    display_name: Optional[str] = Field(default=None, max_length=64)
    role_id: Optional[str] = Field(default=None, min_length=1, max_length=32)
    is_owner: Optional[bool] = None
    is_active: Optional[bool] = None
    instances: Union[str, List[str], None] = None
    permissions_override: Optional[List[str]] = None


class UserPasswordChangeRequest(BaseModel):
    new_password: str = Field(..., min_length=1, max_length=256)
    current_password: Optional[str] = Field(default=None, max_length=256)


# Helpers
def _get_actor_or_401(request: Request) -> Dict[str, Any]:
    actor = rbac_manager.resolve_request_actor(request)
    if actor is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="No autorizado. Inicie sesión en el panel.",
        )
    return actor


def _is_actor_owner(actor: Dict[str, Any]) -> bool:
    return bool(actor.get("legacy_full_access") or actor.get("user", {}).get("is_owner"))


def _actor_has_permission(actor: Dict[str, Any], permission: str, instance_id: Optional[str] = None) -> bool:
    if _is_actor_owner(actor):
        return True
    iid = instance_id or get_current_instance_id()
    return rbac_manager.has_permission(int(actor["user"]["id"]), permission, instance_id=iid)


def _format_user_response(user: Dict[str, Any]) -> Dict[str, Any]:
    """Formatea un usuario sanitizado incluyendo `instance_members` y sin `password_hash`."""
    safe = sanitize_user(user) or {}
    memberships = list(safe.get("memberships") or [])
    safe["instance_members"] = memberships
    return safe


def _enforce_role_permissions_anti_escalation(
    actor: Dict[str, Any],
    permissions: List[str],
    instance_id: str,
) -> None:
    ok, reason = rbac_manager.check_grant_permissions_allowed(
        actor,
        permissions,
        instance_id=instance_id,
    )
    if not ok:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason)


def _enforce_user_assignment_anti_escalation(
    actor: Dict[str, Any],
    *,
    role_id: Optional[str],
    is_owner: Optional[bool],
    instances: Union[str, List[str], None],
    permissions_override: Optional[List[str]],
    override_provided: bool,
    instance_id: str,
) -> None:
    if _is_actor_owner(actor):
        return

    if is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un usuario owner puede otorgar privilegios de owner.",
        )

    if role_id is not None and str(role_id).strip().lower() == "owner":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un usuario owner puede asignar el rol 'owner'.",
        )

    if instances is not None:
        ok_inst, reason_inst = rbac_manager.check_grant_instances_allowed(actor, instances)
        if not ok_inst:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=reason_inst)

    if override_provided and permissions_override is not None:
        _enforce_role_permissions_anti_escalation(actor, permissions_override, instance_id)
    elif role_id is not None:
        role_obj = rbac_manager.get_role(str(role_id).strip().lower())
        if role_obj is not None:
            role_perms = list(role_obj.get("permissions") or [])
            _enforce_role_permissions_anti_escalation(actor, role_perms, instance_id)


# Auth Profile & Permission Catalog
@router.get("/api/auth/me")
async def api_auth_me(request: Request):
    """Devuelve el perfil del usuario autenticado (sanitizado), alcance y permisos efectivos."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    user = sanitize_user(actor["user"]) or {}

    if actor.get("legacy_full_access") or user.get("is_owner"):
        accessible = [WILDCARD_PERMISSION]
        effective = [WILDCARD_PERMISSION]
    else:
        uid = int(user["id"])
        cached_instances = user.get("instances")
        if isinstance(cached_instances, list) and cached_instances:
            accessible = [WILDCARD_PERMISSION] if WILDCARD_PERMISSION in cached_instances else sorted(set(cached_instances))
        else:
            accessible = rbac_manager.get_accessible_instances(uid)
        effective_set = rbac_manager.get_effective_permissions(uid, instance_id=instance_id)
        effective = [WILDCARD_PERMISSION] if WILDCARD_PERMISSION in effective_set else sorted(effective_set)

    mfa_info = {"totp_enabled": False, "backup_codes_remaining": 0, "passkeys_count": 0}
    if user.get("id") is not None:
        try:
            from app.core.database import db as _ark_db
            st = _ark_db.get_user_mfa_state(int(user["id"]))
            mfa_info = {
                "totp_enabled": bool(st.get("totp_enabled")),
                "backup_codes_remaining": len(st.get("backup_code_hashes") or []),
                "passkeys_count": int(st.get("passkeys_count", 0)),
            }
        except Exception:
            pass

    sanitized_profile = {
        "id": user.get("id"),
        "username": user.get("username"),
        "display_name": user.get("display_name"),
        "email": user.get("email", ""),
        "contact": user.get("contact", ""),
        "role_id": user.get("role_id"),
        "role_name": user.get("role_name"),
        "is_owner": bool(user.get("is_owner")),
        "is_active": bool(user.get("is_active")),
        "token_version": user.get("token_version"),
        "totp_enabled": mfa_info["totp_enabled"],
        "backup_codes_remaining": mfa_info["backup_codes_remaining"],
        "passkeys_count": mfa_info["passkeys_count"],
        "created_at": user.get("created_at"),
        "updated_at": user.get("updated_at"),
        "last_login_at": user.get("last_login_at"),
    }

    return {
        "user": sanitized_profile,
        "instance_id": instance_id,
        "accessible_instances": accessible,
        "effective_permissions": effective,
        "permission_catalog": [dict(item) for item in PERMISSION_CATALOG],
    }


@router.get("/api/permissions")
async def api_permissions(request: Request):
    """Devuelve el catálogo completo de permisos para poblar la interfaz de roles/usuarios."""
    _get_actor_or_401(request)
    catalog = [dict(item) for item in PERMISSION_CATALOG]
    return {
        "permissions": catalog,
        "count": len(catalog),
    }


# Roles CRUD
@router.get("/api/roles")
async def api_list_roles(request: Request):
    """Lista roles con sus permisos y conteo de usuarios asignados."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not (
        _actor_has_permission(actor, "roles.manage", instance_id)
        or _actor_has_permission(actor, "users.manage", instance_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'roles.manage' o 'users.manage'.",
        )

    roles = rbac_manager.list_roles_with_counts()
    return {
        "roles": roles,
        "count": len(roles),
    }


@router.post("/api/roles")
async def api_create_role(req: RoleCreateRequest, request: Request):
    """Crea un rol personalizado aplicando validación anti-escalada."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "roles.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'roles.manage'.",
        )

    if WILDCARD_PERMISSION in req.permissions:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El permiso comodín '*' está reservado exclusivamente para el rol 'owner'.",
        )
    _enforce_role_permissions_anti_escalation(actor, req.permissions, instance_id)

    try:
        role = rbac_manager.create_role(
            name=req.name,
            permissions=req.permissions,
            description=req.description,
            role_id=req.id,
        )
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    role_out = dict(role)
    role_out["user_count"] = 0
    activity_manager.log(
        "Seguridad",
        f"Rol personalizado creado: '{role_out['id']}' ({role_out['name']})",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {"success": True, "role": role_out}


@router.put("/api/roles/{role_id}")
async def api_update_role(role_id: str, req: RoleUpdateRequest, request: Request):
    """Actualiza un rol personalizado (rechaza 403 en roles del sistema o escalada)."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "roles.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'roles.manage'.",
        )

    existing = rbac_manager.get_role(role_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Rol no encontrado: '{role_id}'.")
    if existing.get("is_system") or existing.get("id") in SYSTEM_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"El rol del sistema '{existing['id']}' está protegido y no se puede modificar.",
        )

    if req.permissions is not None:
        if WILDCARD_PERMISSION in req.permissions:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="El permiso comodín '*' está reservado exclusivamente para el rol 'owner'.",
            )
        _enforce_role_permissions_anti_escalation(actor, req.permissions, instance_id)

    try:
        updated = rbac_manager.update_role(
            existing["id"],
            name=req.name,
            description=req.description,
            permissions=req.permissions,
        )
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    roles_map = {r["id"]: r for r in rbac_manager.list_roles_with_counts()}
    role_out = roles_map.get(updated["id"], dict(updated))
    activity_manager.log(
        "Seguridad",
        f"Rol personalizado actualizado: '{updated['id']}'",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {"success": True, "role": role_out}


@router.delete("/api/roles/{role_id}")
async def api_delete_role(role_id: str, request: Request):
    """Elimina un rol personalizado si no es del sistema ni tiene usuarios asignados."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "roles.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'roles.manage'.",
        )

    existing = rbac_manager.get_role(role_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Rol no encontrado: '{role_id}'.")
    if existing.get("is_system") or existing.get("id") in SYSTEM_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"El rol del sistema '{existing['id']}' no se puede eliminar.",
        )

    try:
        rbac_manager.delete_role(existing["id"])
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    activity_manager.log(
        "Seguridad",
        f"Rol personalizado eliminado: '{existing['id']}'",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {"success": True, "role_id": existing["id"]}


# Users CRUD & Session/Password Management
@router.get("/api/users")
async def api_list_users(request: Request):
    """Lista usuarios sanitizados junto a sus membresías por instancia."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "users.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'users.manage'.",
        )

    users = [_format_user_response(u) for u in rbac_manager.list_users()]
    return {
        "users": users,
        "count": len(users),
    }


@router.post("/api/users")
async def api_create_user(req: UserCreateRequest, request: Request):
    """Crea un usuario con rol, alcance de instancias y overrides opcionales."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "users.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'users.manage'.",
        )

    override_provided = "permissions_override" in req.model_fields_set
    _enforce_user_assignment_anti_escalation(
        actor,
        role_id=req.role_id,
        is_owner=req.is_owner,
        instances=req.instances,
        permissions_override=req.permissions_override,
        override_provided=override_provided,
        instance_id=instance_id,
    )

    try:
        created = rbac_manager.create_user(
            username=req.username,
            password=req.password,
            role_id=req.role_id,
            display_name=req.display_name,
            is_owner=req.is_owner,
            is_active=req.is_active,
            instances=req.instances,
            permissions_override=req.permissions_override if override_provided else None,
        )
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    activity_manager.log(
        "Seguridad",
        f"Usuario creado: '{created['username']}' (rol: {created['role_id']})",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {"success": True, "user": _format_user_response(created)}


@router.put("/api/users/{user_id}")
async def api_update_user(user_id: int, req: UserUpdateRequest, request: Request):
    """Actualiza un usuario, su rol, alcance o overrides de permisos."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "users.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'users.manage'.",
        )

    target = rbac_manager.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Usuario no encontrado: {user_id}.")

    if target.get("is_owner") and not _is_actor_owner(actor):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un usuario owner puede modificar a otro usuario owner.",
        )

    override_provided = "permissions_override" in req.model_fields_set
    _enforce_user_assignment_anti_escalation(
        actor,
        role_id=req.role_id,
        is_owner=req.is_owner,
        instances=req.instances,
        permissions_override=req.permissions_override,
        override_provided=override_provided,
        instance_id=instance_id,
    )

    update_kwargs: Dict[str, Any] = {
        "display_name": req.display_name,
        "role_id": req.role_id,
        "is_owner": req.is_owner,
        "is_active": req.is_active,
        "instances": req.instances,
    }
    if override_provided:
        update_kwargs["permissions_override"] = req.permissions_override

    try:
        updated = rbac_manager.update_user(user_id, **update_kwargs)
    except AntiLockoutError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    activity_manager.log(
        "Seguridad",
        f"Usuario actualizado: '{updated['username']}' (rol: {updated['role_id']}, activo: {updated['is_active']})",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {"success": True, "user": _format_user_response(updated)}


@router.delete("/api/users/{user_id}")
async def api_delete_user(user_id: int, request: Request):
    """Elimina un usuario respetando anti-escalada y anti-lockout."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "users.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'users.manage'.",
        )

    target = rbac_manager.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Usuario no encontrado: {user_id}.")

    if target.get("is_owner") and not _is_actor_owner(actor):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un usuario owner puede eliminar a un usuario owner.",
        )

    try:
        rbac_manager.delete_user(user_id)
    except AntiLockoutError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    activity_manager.log(
        "Seguridad",
        f"Usuario eliminado: '{target['username']}' (ID {user_id})",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {"success": True, "user_id": user_id}


@router.post("/api/users/{user_id}/password")
async def api_change_user_password(user_id: int, req: UserPasswordChangeRequest, request: Request):
    """Cambia la contraseña de un usuario e incrementa `token_version` (invalida sesiones previas)."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    actor_id = int(actor["user"].get("id") or 0)
    is_self = (not actor.get("legacy_full_access")) and (actor_id == int(user_id))
    has_manage = _actor_has_permission(actor, "users.manage", instance_id)

    if not is_self and not has_manage:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'users.manage' o ser el propio usuario.",
        )

    target = rbac_manager.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Usuario no encontrado: {user_id}.")

    if not is_self and target.get("is_owner") and not _is_actor_owner(actor):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un usuario owner puede cambiar la contraseña de un usuario owner.",
        )

    # Si es el propio usuario (sin users.manage o cuando provee current_password), verificar contraseña actual
    if is_self and (not has_manage or req.current_password is not None):
        if not req.current_password or not rbac_manager.verify_user_password(user_id, req.current_password):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="La contraseña actual es incorrecta.",
            )

    try:
        updated = rbac_manager.change_user_password(user_id, req.new_password)
    except RBACError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    activity_manager.log(
        "Seguridad",
        f"Contraseña actualizada para '{updated['username']}' (sesiones previas revocadas)",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {
        "success": True,
        "user": _format_user_response(updated),
        "token_version": updated["token_version"],
    }


@router.post("/api/users/{user_id}/revoke-sessions")
async def api_revoke_user_sessions(user_id: int, request: Request):
    """Revoca todas las sesiones activas de un usuario incrementando `token_version`."""
    actor = _get_actor_or_401(request)
    instance_id = get_current_instance_id()
    if not _actor_has_permission(actor, "users.manage", instance_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requiere permiso 'users.manage'.",
        )

    target = rbac_manager.get_user(user_id)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Usuario no encontrado: {user_id}.")

    if target.get("is_owner") and not _is_actor_owner(actor):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Solo un usuario owner puede revocar las sesiones de un usuario owner.",
        )

    new_tv = revoke_user_sessions(user_id)
    if new_tv is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="No se pudieron revocar las sesiones del usuario.",
        )

    activity_manager.log(
        "Seguridad",
        f"Sesiones revocadas para '{target['username']}' (nueva token_version={new_tv})",
        str(actor["user"].get("username") or "Sistema"),
    )
    return {
        "success": True,
        "user_id": user_id,
        "token_version": new_tv,
    }
