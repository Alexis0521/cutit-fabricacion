from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_fabricacion_service
from app.core.exceptions import DomainError
from app.core.security import current_user
from app.domain.enums.estados import EstadoFabricacion
from app.main import app


@pytest.fixture
def api_client():
    previous_overrides = app.dependency_overrides.copy()
    service = Mock()
    service.registrar_desde_notificacion = AsyncMock()
    service.marcar_notificacion_atendida = AsyncMock()
    service.consultar_notificaciones_bajo_stock = AsyncMock()
    service.marcar_notificacion_leida = AsyncMock()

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


def test_marcar_notificacion_atendida_exitosamente(api_client):
    client, service = api_client
    notification_id = uuid4()

    service.marcar_notificacion_atendida.return_value = {
        "mensaje": "Notificación marcada como atendida correctamente",
        "notificacionId": str(notification_id),
        "ordenId": "ORD-000099",
        "notificacionAtendida": True,
    }

    response = client.patch(
        f"/fabricaciones/desde-notificacion/{notification_id}/atendida"
    )

    assert response.status_code == 200
    assert response.json()["ordenId"] == "ORD-000099"
    assert response.json()["notificacionAtendida"] is True

    service.marcar_notificacion_atendida.assert_awaited_once_with(
        notification_id
    )

    service.registrar_desde_notificacion.assert_not_awaited()


def test_marcar_notificacion_atendida_requiere_gerente(api_client):
    client, service = api_client

    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE"
    }

    response = client.patch(
        f"/fabricaciones/desde-notificacion/{uuid4()}/atendida"
    )

    assert response.status_code == 403

    service.marcar_notificacion_atendida.assert_not_awaited()


def test_marcar_notificacion_atendida_sin_credenciales(api_client):
    client, service = api_client

    app.dependency_overrides.pop(current_user, None)

    response = client.patch(
        f"/fabricaciones/desde-notificacion/{uuid4()}/atendida"
    )

    assert response.status_code == 401

    service.marcar_notificacion_atendida.assert_not_awaited()


def test_marcar_notificacion_atendida_uuid_invalido(api_client):
    client, service = api_client

    response = client.patch(
        "/fabricaciones/desde-notificacion/uuid-invalido/atendida"
    )

    assert response.status_code == 422

    service.marcar_notificacion_atendida.assert_not_awaited()


@pytest.mark.parametrize(
    ("codigo", "mensaje"),
    [
        (404, "Notificación no encontrada"),
        (409, "No existe una orden en curso que cubra la demanda"),
        (422, "No fue posible obtener los datos de la orden desde la notificación"),
        (503, "El módulo de Notificaciones no está disponible por el momento"),
    ],
)
def test_marcar_notificacion_atendida_errores(
    api_client,
    codigo,
    mensaje,
):
    client, service = api_client

    service.marcar_notificacion_atendida.side_effect = DomainError(
        mensaje,
        codigo,
    )

    response = client.patch(
        f"/fabricaciones/desde-notificacion/{uuid4()}/atendida"
    )

    assert response.status_code == codigo
    assert response.json()["detail"] == mensaje


def test_marcar_notificacion_atendida_error_inesperado(api_client):
    client, service = api_client

    service.marcar_notificacion_atendida.side_effect = RuntimeError(
        "Error inesperado"
    )

    response = client.patch(
        f"/fabricaciones/desde-notificacion/{uuid4()}/atendida"
    )

    assert response.status_code == 500
    assert response.json()["detail"] == (
        "La operación no pudo completarse, intente nuevamente más tarde"
    )


def test_hu08_endpoint_consulta(api_client):
    client, service = api_client

    service.consultar_notificaciones_bajo_stock.return_value = {
        "items": []
    }

    response = client.get("/notificaciones/estado")

    assert response.status_code == 200
    assert response.json() == {"items": []}

    service.consultar_notificaciones_bajo_stock.assert_awaited_once_with(
        leida=None,
        desde=None,
        hasta=None,
    )


def test_hu08_endpoint_filtro_no_leidas(api_client):
    client, service = api_client

    service.consultar_notificaciones_bajo_stock.return_value = {
        "items": []
    }

    response = client.get(
        "/notificaciones/estado",
        params={"leida": "false"},
    )

    assert response.status_code == 200

    service.consultar_notificaciones_bajo_stock.assert_awaited_once_with(
        leida=False,
        desde=None,
        hasta=None,
    )


def test_hu08_endpoint_marcar_leida(api_client):
    client, service = api_client
    notification_id = uuid4()

    service.marcar_notificacion_leida.return_value = {
        "mensaje": "Notificación marcada como leída"
    }

    response = client.patch(
        f"/notificaciones/estado/{notification_id}/leida"
    )

    assert response.status_code == 200
    assert response.json() == {
        "mensaje": "Notificación marcada como leída"
    }

    service.marcar_notificacion_leida.assert_awaited_once_with(
        notification_id
    )


@pytest.mark.parametrize(
    ("metodo", "ruta"),
    [
        ("GET", "/notificaciones/estado"),
        ("PATCH", f"/notificaciones/estado/{uuid4()}/leida"),
    ],
)
def test_hu08_requiere_rol_gerente(api_client, metodo, ruta):
    client, service = api_client

    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE"
    }

    response = client.request(metodo, ruta)

    assert response.status_code == 403
    assert response.json()["detail"] == (
        "No tiene autorización para realizar esta operación"
    )

    service.consultar_notificaciones_bajo_stock.assert_not_awaited()
    service.marcar_notificacion_leida.assert_not_awaited()


@pytest.mark.parametrize(
    ("metodo", "ruta"),
    [
        ("GET", "/notificaciones/estado"),
        ("PATCH", f"/notificaciones/estado/{uuid4()}/leida"),
    ],
)
def test_hu08_requiere_credenciales(api_client, metodo, ruta):
    client, _ = api_client

    app.dependency_overrides.pop(current_user, None)

    response = client.request(metodo, ruta)

    assert response.status_code == 401


@pytest.mark.parametrize(
    "params",
    [
        {"desde": "fecha-invalida"},
        {"hasta": "fecha-invalida"},
        {"leida": "valor-invalido"},
    ],
)
def test_hu08_parametros_invalidos(api_client, params):
    client, service = api_client

    response = client.get(
        "/notificaciones/estado",
        params=params,
    )

    assert response.status_code == 422
    service.consultar_notificaciones_bajo_stock.assert_not_awaited()


def test_hu08_uuid_invalido(api_client):
    client, service = api_client

    response = client.patch(
        "/notificaciones/estado/uuid-invalido/leida"
    )

    assert response.status_code == 422
    service.marcar_notificacion_leida.assert_not_awaited()