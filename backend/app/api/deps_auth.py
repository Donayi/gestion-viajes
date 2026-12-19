from collections.abc import Callable

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from app.crud.crud_usuarios import get_user_with_role_and_operador
from app.db.deps import get_db
from app.models.models import Operador, Usuario
from app.core.security import JWTError, decode_access_token
from app.services.audit_context import bind_authenticated_actor, get_audit_state


oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")


def normalize_role_name(role_name: str | None) -> str:
    return (role_name or "").strip().upper()


def is_admin_role_name(role_name: str | None) -> bool:
    normalized = normalize_role_name(role_name)
    return normalized == "ADMIN" or normalized.startswith("ADMIN_")


def is_mantenimiento_role_name(role_name: str | None) -> bool:
    return normalize_role_name(role_name) == "MANTENIMIENTO"


def is_admin_user(user: Usuario) -> bool:
    return is_admin_role_name(user.rol.nombre if user.rol else None)


def is_mantenimiento_user(user: Usuario) -> bool:
    return is_mantenimiento_role_name(user.rol.nombre if user.rol else None)


def get_current_user(
    request: Request,
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
) -> Usuario:
    credentials_exception = HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="No fue posible validar las credenciales",
        headers={"WWW-Authenticate": "Bearer"},
    )

    try:
        payload = decode_access_token(token)
        subject = payload.get("sub")
        if subject is None:
            raise credentials_exception
        user_id = int(subject)
    except (JWTError, ValueError):
        raise credentials_exception

    user = get_user_with_role_and_operador(db, user_id)
    if not user:
        raise credentials_exception

    if not user.activo:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El usuario está inactivo",
        )

    state = get_audit_state(request.scope)
    if state is not None and state.enabled:
        bind_authenticated_actor(
            state,
            usuario_id=user.id_usuario,
            username=user.username,
            nombre=f"{user.nombre} {user.apellido}".strip(),
            rol=user.rol.nombre if user.rol else "",
        )
    return user


def require_admin_exacto(current_user: Usuario = Depends(get_current_user)) -> Usuario:
    if normalize_role_name(current_user.rol.nombre if current_user.rol else None) != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No tienes permisos para acceder a este recurso",
        )
    return current_user


def require_roles(*roles: str) -> Callable[..., Usuario]:
    allowed_roles = {normalize_role_name(role) for role in roles}

    def dependency(current_user: Usuario = Depends(get_current_user)) -> Usuario:
        current_role = normalize_role_name(current_user.rol.nombre)
        allowed = current_role in allowed_roles

        if not allowed and "ADMIN" in allowed_roles and is_admin_role_name(current_role):
            allowed = True

        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tienes permisos para acceder a este recurso",
            )
        return current_user

    return dependency


require_admin = require_roles("ADMIN")
require_admin_or_operador = require_roles("ADMIN", "OPERADOR")
require_mantenimiento = require_roles("MANTENIMIENTO")
require_admin_or_mantenimiento = require_roles("ADMIN", "MANTENIMIENTO")
require_admin_or_operador_or_mantenimiento = require_roles("ADMIN", "OPERADOR", "MANTENIMIENTO")


def get_current_operador_or_403(
    current_user: Usuario = Depends(get_current_user),
) -> Operador:
    if normalize_role_name(current_user.rol.nombre) != "OPERADOR" or current_user.operador is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="El usuario actual no tiene perfil de operador",
        )
    return current_user.operador
