from datetime import UTC, datetime, timedelta
from unittest.mock import Mock

import jwt
import pytest
from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import health
from app.core.config import Settings, settings
from app.core.security import current_user
from app.infrastructure.database.connection import Base
from app.main import app


@pytest.mark.parametrize(("cambios", "codigo"), [
    ({"exp": None}, 401),
    ({"exp": "9999999999"}, 401),
    ({"exp": True}, 401),
    ({"exp": float("inf")}, 401),
    ({"exp": 0}, 401),
    ({"sub": None}, 401),
    ({"sub": " "}, 401),
    ({"sub": 123}, 401),
    ({"role": None}, 403),
    ({"role": ["FABRICANTE"]}, 403),
    ({"role": "ADMIN"}, 403),
    ({}, 200),
])
def test_jwt_exige_exp_vigente_identidad_y_rol_conocido(cambios, codigo):
    claims = {
        "sub": "usuario",
        "role": "FABRICANTE",
        "exp": datetime.now(UTC) + timedelta(minutes=2),
    }
    claims.update(cambios)
    token = jwt.encode(claims, settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm)
    credencial = HTTPAuthorizationCredentials(scheme="Bearer", credentials=token)
    if codigo == 200:
        assert current_user(credencial)["sub"] == "usuario"
    else:
        with pytest.raises(HTTPException) as fallo:
            current_user(credencial)
        assert fallo.value.status_code == codigo
        assert token not in fallo.value.detail


def test_settings_rechaza_modo_desconocido_y_oculta_secretos(monkeypatch):
    monkeypatch.setenv("EXTERNAL_MODE", "typo")
    with pytest.raises(ValidationError, match="external_mode"):
        Settings()
    repr_config = repr(settings)
    assert settings.jwt_secret.get_secret_value() not in repr_config
    assert settings.database_url not in repr_config
    assert settings.callback_api_key.get_secret_value() not in repr_config


def test_app_no_crea_esquema_en_arranque_y_health_oculta_error_de_conexion(monkeypatch):
    crear = Mock(side_effect=AssertionError("Alembic administra el esquema"))
    conectar = Mock(side_effect=SQLAlchemyError("error privado de conexion"))
    monkeypatch.setattr(Base.metadata, "create_all", crear)
    monkeypatch.setattr(health.engine, "connect", conectar)
    with TestClient(app) as cliente:
        respuesta = cliente.get("/health")
    crear.assert_not_called()
    conectar.assert_called_once()
    assert respuesta.status_code == 503
    assert respuesta.json() == {"detail": "Base de datos no disponible"}
