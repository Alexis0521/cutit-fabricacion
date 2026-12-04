import math
from collections.abc import Callable
from typing import Any

import jwt
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings

bearer = HTTPBearer(auto_error=False)


def current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> dict[str, Any]:
    if credentials is None:
        raise HTTPException(
            status_code=401,
            detail="Acceso no autorizado",
        )

    try:
        payload = jwt.decode(
            credentials.credentials,
            settings.jwt_secret.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
            options={"require": ["exp", "sub"]},
        )
    except (jwt.PyJWTError, TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(
            status_code=401,
            detail="Acceso no autorizado",
        ) from exc

    expiracion = payload["exp"]
    identidad = payload["sub"]
    if (
        type(expiracion) not in (int, float)
        or (isinstance(expiracion, float) and not math.isfinite(expiracion))
        or not isinstance(identidad, str)
        or not identidad.strip()
    ):
        raise HTTPException(status_code=401, detail="Acceso no autorizado")

    role = payload.get("role")

    if not isinstance(role, str) or role not in settings.allowed_roles:
        raise HTTPException(
            status_code=403,
            detail="No tiene autorización para realizar esta operación",
        )

    return payload


def require_roles(*roles: str) -> Callable[..., dict[str, Any]]:
    def dependency(
        user: dict[str, Any] = Depends(current_user),
    ) -> dict[str, Any]:
        if user.get("role") not in roles:
            raise HTTPException(
                status_code=403,
                detail="No tiene autorización para realizar esta operación",
            )
        return user

    return dependency