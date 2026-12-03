from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest

from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion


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


@pytest.fixture
def notificacion_completa(service, monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")

    notification_id = uuid4()

    service.notificaciones.obtener_estado.return_value = {
        "id": str(notification_id),
        "tipo": "STOCK_BAJO_PRODUCTO",
        "datos": {
            "productoId": "CAD-1",
            "nombre": "Cadena diamantada",
            "stockActual": 2,
            "stockMinimo": 10,
            "tipoProducto": "Cadena",
            "referenciaProducto": "CAD-1",
            "cantidad": 8,
            "especificaciones": {
                "paso": "3/8",
                "calibre": "0.050",
            },
        },
    }

    service.materiales = Mock()

    service.materiales.obtener_material = AsyncMock(
        return_value={"id": "CAD-1", "estado": "ACTIVO"}
    )

    service.materiales.obtener_formula = AsyncMock(
        return_value={"estado": "APROBADA", "version": "1"}
    )

    service.repo = Mock()

    service.repo.buscar_orden_que_cubre_demanda.return_value = None

    def guardar(entity):
        entity.id = "ORD-000001"
        return entity

    service.repo.save.side_effect = guardar

    service.notificaciones.marcar_como_leida = AsyncMock(
        return_value={
            "mensaje": "Notificación marcada como leída"
        }
    )

    return notification_id


@pytest.mark.anyio
async def test_hu09_registra_orden_y_marca_notificacion(
    service,
    notificacion_completa,
):
    resultado = await service.registrar_desde_notificacion(
        notificacion_completa
    )

    assert isinstance(resultado, Fabricacion)
    assert resultado.id == "ORD-000001"
    assert resultado.cantidad == 8
    assert resultado.referencia_material == "CAD-1"
    assert resultado.tipo_producto.value == "Cadena"
    assert resultado.estado.value == "Registrada"
    assert resultado.especificaciones == {
        "paso": "3/8",
        "calibre": "0.050",
    }

    service.repo.save.assert_called_once()

    service.repo.buscar_orden_que_cubre_demanda.assert_called_once_with(
        "CAD-1", 8
    )

    service.notificaciones.marcar_como_leida.assert_awaited_once_with(
        str(notificacion_completa)
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "estado",
    [
        "BORRADOR",
        "EVALUANDO_PATENTE",
        "RECHAZADA_POR_INFRACCION",
        "DESCONTINUADA",
        None,
    ],
)
async def test_hu09_rechaza_formula_no_aprobada(
    service,
    notificacion_completa,
    estado,
):
    service.materiales.obtener_formula.return_value = {
        "estado": estado
    }

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(
            notificacion_completa
        )

    assert error.value.status_code == 422
    assert error.value.extra["campo"] == "formula"

    service.repo.save.assert_not_called()
    service.notificaciones.marcar_como_leida.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("metodo", "campo"),
    [
        ("obtener_material", "referenciaProducto"),
        ("obtener_formula", "formula"),
    ],
)
async def test_hu09_rechaza_recurso_inexistente(
    service,
    notificacion_completa,
    metodo,
    campo,
):
    request = httpx.Request(
        "GET",
        "https://materiales.example.com/recurso",
    )

    response = httpx.Response(404, request=request)

    getattr(service.materiales, metodo).side_effect = (
        httpx.HTTPStatusError(
            "Not found",
            request=request,
            response=response,
        )
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(
            notificacion_completa
        )

    assert error.value.status_code == 422
    assert error.value.extra["campo"] == campo

    service.repo.save.assert_not_called()
    service.notificaciones.marcar_como_leida.assert_not_awaited()


@pytest.mark.anyio
async def test_hu09_no_registra_orden_duplicada(
    service,
    notificacion_completa,
):
    orden_existente = Mock()
    orden_existente.id = "ORD-000099"

    service.repo.buscar_orden_que_cubre_demanda.return_value = (
        orden_existente
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(
            notificacion_completa
        )

    assert error.value.status_code == 409

    assert error.value.message == (
        "Ya existe una orden en curso que cubre la demanda de este producto"
    )

    assert error.value.extra["ordenId"] == "ORD-000099"
    assert error.value.extra["puedeMarcarComoAtendida"] is True

    service.repo.save.assert_not_called()
    service.notificaciones.marcar_como_leida.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "metodo",
    ["obtener_material", "obtener_formula"],
)
async def test_hu09_materiales_no_disponible(
    service,
    notificacion_completa,
    metodo,
):
    getattr(service.materiales, metodo).side_effect = (
        httpx.ConnectError("Servicio no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(
            notificacion_completa
        )

    assert error.value.status_code == 503

    service.repo.save.assert_not_called()
    service.notificaciones.marcar_como_leida.assert_not_awaited()


@pytest.mark.anyio
async def test_hu09_falla_al_marcar_notificacion(
    service,
    notificacion_completa,
):
    service.notificaciones.marcar_como_leida.side_effect = (
        httpx.ConnectError("Servicio no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(
            notificacion_completa
        )

    assert error.value.status_code == 503
    assert error.value.extra["ordenId"] == "ORD-000001"
    assert error.value.extra["ordenRegistrada"] is True
    assert error.value.extra["notificacionAtendida"] is False

    service.repo.save.assert_called_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("tipoProducto", "Motosierra"),
        ("tipoProducto", None),
        ("referenciaProducto", ""),
        ("referenciaProducto", None),
        ("cantidad", 0),
        ("cantidad", -5),
        ("cantidad", 2.5),
        ("cantidad", True),
        ("cantidad", "8"),
        ("especificaciones", {}),
        ("especificaciones", None),
    ],
)
async def test_hu09_rechaza_datos_invalidos(
    service,
    notificacion_completa,
    campo,
    valor,
):
    datos = service.notificaciones.obtener_estado.return_value["datos"]
    datos[campo] = valor

    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(
            notificacion_completa
        )

    assert error.value.status_code == 422
    assert error.value.message == (
        "No fue posible obtener los datos de la orden desde la notificación"
    )

    service.repo.save.assert_not_called()
    service.notificaciones.marcar_como_leida.assert_not_awaited()


@pytest.mark.anyio
async def test_hu09_marcar_notificacion_atendida(
    service,
    notificacion_completa,
):
    orden = Mock()
    orden.id = "ORD-000099"

    service.repo.buscar_orden_que_cubre_demanda.return_value = orden

    resultado = await service.marcar_notificacion_atendida(
        notificacion_completa
    )

    assert resultado["ordenId"] == "ORD-000099"
    assert resultado["notificacionAtendida"] is True
    assert resultado["notificacionId"] == str(notificacion_completa)

    service.repo.buscar_orden_que_cubre_demanda.assert_called_once_with(
        "CAD-1", 8
    )

    service.notificaciones.marcar_como_leida.assert_awaited_once_with(
        str(notificacion_completa)
    )

    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_hu09_no_atender_sin_orden_que_cubra_demanda(
    service,
    notificacion_completa,
):
    service.repo.buscar_orden_que_cubre_demanda.return_value = None

    with pytest.raises(DomainError) as error:
        await service.marcar_notificacion_atendida(
            notificacion_completa
        )

    assert error.value.status_code == 409

    service.notificaciones.marcar_como_leida.assert_not_awaited()
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_hu09_error_al_atender_manualmente(
    service,
    notificacion_completa,
):
    service.repo.buscar_orden_que_cubre_demanda.return_value = Mock(
        id="ORD-000099"
    )

    service.notificaciones.marcar_como_leida.side_effect = (
        httpx.ConnectError("Servicio no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.marcar_notificacion_atendida(
            notificacion_completa
        )

    assert error.value.status_code == 503

    service.repo.save.assert_not_called()