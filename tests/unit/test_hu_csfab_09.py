from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from app.application.services.fabricacion_service import FabricacionService
from app.core.exceptions import DomainError


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def service():
    instance = FabricacionService(Mock())
    instance.notificaciones = Mock()
    instance.notificaciones.obtener_estado = AsyncMock()
    return instance


@pytest.mark.anyio
async def test_notificacion_de_stock_actual_no_aporta_datos_suficientes(service):
    notification_id = uuid4()
    service.repo.save = Mock()
    service.notificaciones.obtener_estado.return_value = {
        "id": str(notification_id),
        "tipo": "STOCK_BAJO_PRODUCTO",
        "datos": {
            "productoId": "CAD-1",
            "nombre": "Cadena",
            "stockActual": 2,
            "stockMinimo": 10,
        },
    }

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(notification_id)

    assert error.value.status_code == 422
    assert error.value.message == (
        "No fue posible obtener los datos de la orden desde la notificación"
    )
    assert error.value.extra["datosDisponibles"] == [
        "nombre",
        "productoId",
        "stockActual",
        "stockMinimo",
    ]
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_rechaza_notificacion_que_no_es_de_producto_con_stock_bajo(service):
    notification_id = uuid4()
    service.notificaciones.obtener_estado.return_value = {
        "id": str(notification_id),
        "tipo": "CONDICION_URGENTE",
        "datos": {},
    }

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(notification_id)

    assert error.value.status_code == 422
    assert error.value.message == (
        "La notificación no corresponde a una alerta de bajo stock de producto"
    )


@pytest.mark.anyio
async def test_traduce_notificacion_inexistente(service):
    notification_id = uuid4()
    request = httpx.Request("GET", "https://notifications/notificaciones/estado/id")
    response = httpx.Response(404, json={"mensaje": "Notificación no encontrada"}, request=request)
    service.notificaciones.obtener_estado.side_effect = httpx.HTTPStatusError(
        "Not found",
        request=request,
        response=response,
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(notification_id)

    assert error.value.status_code == 404
    assert error.value.message == "Notificación no encontrada"


@pytest.mark.anyio
async def test_404_sin_contrato_de_notificacion_se_traduce_a_servicio_no_disponible(
    service,
):
    notification_id = uuid4()
    request = httpx.Request("GET", "https://notifications/notificaciones/estado/id")
    response = httpx.Response(404, json={"detail": "Not Found"}, request=request)
    service.notificaciones.obtener_estado.side_effect = httpx.HTTPStatusError(
        "Not found",
        request=request,
        response=response,
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(notification_id)

    assert error.value.status_code == 503
    assert error.value.message == (
        "El módulo de Notificaciones no está disponible por el momento"
    )


@pytest.mark.anyio
async def test_error_de_comunicacion_con_notificaciones_se_traduce_a_503(service):
    notification_id = uuid4()
    service.notificaciones.obtener_estado.side_effect = httpx.ConnectError(
        "connection failed"
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(notification_id)

    assert error.value.status_code == 503
    assert error.value.message == (
        "El módulo de Notificaciones no está disponible por el momento"
    )
