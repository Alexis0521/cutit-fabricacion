from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_fabricacion_service
from app.core.security import current_user
from app.domain.enums.estados import EstadoFabricacion
from app.main import app


@pytest.fixture
def api_client():
    previous_overrides = app.dependency_overrides.copy()
    service = Mock()
    service.registrar_desde_notificacion = AsyncMock()

    app.dependency_overrides[get_fabricacion_service] = lambda: service
    app.dependency_overrides[current_user] = lambda: {
        "role": "GERENTE_FABRICACION"
    }

    yield TestClient(app), service

    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous_overrides)


def test_desde_notificacion_entrega_el_id_al_servicio(api_client):
    client, service = api_client
    notification_id = uuid4()
    service.registrar_desde_notificacion.return_value = Mock(
        id="ORD-000123",
        estado=EstadoFabricacion.REGISTRADA,
    )

    response = client.post(
        "/fabricaciones/desde-notificacion",
        json={"notificacionId": str(notification_id)},
    )

    assert response.status_code == 201
    assert response.json() == {
        "mensaje": "Orden de fabricación registrada correctamente",
        "id": "ORD-000123",
        "estado": "Registrada",
    }
    service.registrar_desde_notificacion.assert_awaited_once_with(notification_id)


def test_desde_notificacion_requiere_rol_gerente(api_client):
    client, _ = api_client
    app.dependency_overrides[current_user] = lambda: {"role": "FABRICANTE"}

    response = client.post(
        "/fabricaciones/desde-notificacion",
        json={"notificacionId": str(uuid4())},
    )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "No tiene autorización para realizar esta operación"
    }


@pytest.mark.parametrize(
    "payload",
    [
        {"notificacionId": "not-a-uuid"},
        {"notificacionId": str(uuid4()), "cantidad": 10},
        {},
    ],
)
def test_desde_notificacion_valida_el_contrato_de_entrada(api_client, payload):
    client, service = api_client

    response = client.post("/fabricaciones/desde-notificacion", json=payload)

    assert response.status_code == 422
    service.registrar_desde_notificacion.assert_not_called()


def test_atencion_manual_no_se_publica_en_openapi(api_client):
    client, _ = api_client
    assert "/fabricaciones/desde-notificacion/{notificacion_id}/atendida" not in (
        client.get("/openapi.json").json()["paths"]
    )
