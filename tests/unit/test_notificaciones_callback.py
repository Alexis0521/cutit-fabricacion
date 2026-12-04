import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.api.dependencies import get_db
from app.core.config import settings
from app.infrastructure.database.connection import Base
from app.infrastructure.database.models import NotificacionCallbackModel
from app.main import app

CALLBACK_SECRET = "callback-secret-with-at-least-32-bytes"
TIMESTAMP = datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@pytest.fixture
def callback_client(monkeypatch):
    previous_overrides = app.dependency_overrides.copy()
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    test_session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        with test_session() as db:
            yield db

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(
        settings,
        "notificaciones_callback_secret",
        SecretStr(CALLBACK_SECRET),
    )

    with TestClient(app) as client:
        yield client, test_session

    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous_overrides)
    Base.metadata.drop_all(engine)
    engine.dispose()


def signed_headers(
    payload: dict,
    notification_id: str | None = None,
    timestamp: str = TIMESTAMP,
) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    signature = hmac.new(
        CALLBACK_SECRET.encode("utf-8"),
        timestamp.encode("utf-8") + b"." + body,
        hashlib.sha256,
    ).hexdigest()
    return body, {
        "X-Notification-Id": notification_id or payload["id"],
        "X-Timestamp": timestamp,
        "X-Signature": signature,
    }


def make_notification_payload() -> dict:
    return {
        "id": str(uuid4()),
        "tipo": "CONDICION_URGENTE",
        "equipoEmisor": "fabricacion",
        "equipoDestino": "fabricacion",
        "fechaRegistro": "2026-12-01T21:59:00Z",
        "mensaje": "Condición urgente",
        "datos": {
            "codigoCondicion": "PARADA-01",
            "descripcion": "Parada de línea",
        },
    }


def make_low_stock_payload() -> dict:
    return {
        "id": str(uuid4()),
        "tipo": "STOCK_BAJO_PRODUCTO",
        "equipoEmisor": "inventario",
        "equipoDestino": "fabricacion",
        "fechaRegistro": "2026-12-01T21:59:00Z",
        "mensaje": "Stock bajo",
        "datos": {
            "productoId": "CAD-3-8-050",
            "nombre": "Cadena 3/8",
            "stockActual": 5,
            "stockMinimo": 20,
        },
    }


def test_callback_acepta_firma_valida_y_persiste_notificacion(callback_client):
    client, test_session = callback_client
    payload = make_notification_payload()
    body, headers = signed_headers(payload)

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 204
    with test_session() as db:
        saved = db.get(NotificacionCallbackModel, payload["id"])
        assert saved is not None
        assert saved.payload["datos"]["codigoCondicion"] == "PARADA-01"


def test_callback_acepta_notificacion_de_producto_con_stock_bajo(callback_client):
    client, test_session = callback_client
    payload = make_low_stock_payload()
    body, headers = signed_headers(payload)

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 204
    with test_session() as db:
        saved = db.get(NotificacionCallbackModel, payload["id"])
        assert saved is not None
        assert saved.payload["datos"]["stockActual"] == 5


def test_callback_rechaza_datos_de_tipo_incompletos(callback_client):
    client, test_session = callback_client
    payload = make_notification_payload()
    del payload["datos"]["codigoCondicion"]
    body, headers = signed_headers(payload)

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 422
    with test_session() as db:
        assert db.scalar(select(NotificacionCallbackModel)) is None


def test_callback_rechaza_firma_invalida(callback_client):
    client, test_session = callback_client
    payload = make_notification_payload()
    body, headers = signed_headers(payload)
    headers["X-Signature"] = "0" * 64

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 401
    with test_session() as db:
        assert db.scalar(select(NotificacionCallbackModel)) is None


def test_callback_ignora_reenvios_con_el_mismo_notification_id(callback_client):
    client, test_session = callback_client
    payload = make_notification_payload()
    body, headers = signed_headers(payload)

    first = client.post("/notificaciones/callbacks", content=body, headers=headers)
    repeated = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert first.status_code == 204
    assert repeated.status_code == 204
    with test_session() as db:
        assert len(db.scalars(select(NotificacionCallbackModel)).all()) == 1


def test_callback_rechaza_id_de_header_que_no_coincide_con_el_cuerpo(callback_client):
    client, _ = callback_client
    payload = make_notification_payload()
    body, headers = signed_headers(payload, str(uuid4()))

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 401


def test_callback_rechaza_timestamp_sin_zona_horaria(callback_client):
    client, _ = callback_client
    payload = make_notification_payload()
    body, headers = signed_headers(payload)
    headers["X-Timestamp"] = "2026-12-01T22:00:00"

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 401


@pytest.mark.parametrize("offset_minutes", [-6, 6])
def test_callback_rechaza_timestamp_fuera_de_la_ventana(callback_client, offset_minutes):
    client, _ = callback_client
    payload = make_notification_payload()
    timestamp = (
        datetime.now(UTC) + timedelta(minutes=offset_minutes)
    ).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    body, headers = signed_headers(payload, timestamp=timestamp)

    response = client.post("/notificaciones/callbacks", content=body, headers=headers)

    assert response.status_code == 401


def test_callback_indica_secreto_no_configurado(callback_client, monkeypatch):
    client, _ = callback_client
    monkeypatch.setattr(settings, "notificaciones_callback_secret", SecretStr(""))

    response = client.post(
        "/notificaciones/callbacks",
        content=b"{}",
        headers={
            "X-Notification-Id": str(uuid4()),
            "X-Timestamp": TIMESTAMP,
            "X-Signature": "0" * 64,
        },
    )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "El secreto de callback de Notificaciones no está configurado"
    }


def test_callback_rechaza_alerta_de_stock_que_no_emite_inventario(callback_client):
    client, test_session = callback_client
    payload = make_low_stock_payload()
    payload["equipoEmisor"] = "fabricacion"
    body, headers = signed_headers(payload)
    response = client.post("/notificaciones/callbacks", content=body, headers=headers)
    assert response.status_code == 422
    with test_session() as db:
        assert db.scalar(select(NotificacionCallbackModel)) is None
