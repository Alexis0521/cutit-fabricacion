from datetime import UTC, datetime
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.infrastructure.external.notificaciones_client import NotificacionesClient


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def service():
    service = FabricacionService(Mock())
    service.repo = Mock()
    service.notificaciones = Mock()
    service.notificaciones.consultar_bajo_stock = AsyncMock(
        return_value=[]
    )
    service.notificaciones.marcar_como_leida = AsyncMock()
    return service


def crear_notificacion(actual=5, minimo=20, **cambios):
    return {
        "id": str(uuid4()),
        "tipo": "STOCK_BAJO_PRODUCTO",
        "destino": "fabricacion",
        "mensaje": "Stock bajo de producto terminado",
        "estado": "publicada",
        "productoId": "PT-001",
        "nombre": "Cadena 3/8",
        "stockActual": actual,
        "stockMinimo": minimo,
        "fechaRegistro": "2026-10-20T14:30:00Z",
        "leida": False,
        **cambios,
    }


@pytest.mark.anyio
async def test_hu08_consultar_notificaciones(service):
    notificacion = crear_notificacion()

    service.notificaciones.consultar_bajo_stock.return_value = [
        notificacion
    ]

    resultado = await service.consultar_notificaciones_bajo_stock()

    assert len(resultado["items"]) == 1

    item = resultado["items"][0]

    assert item == {
        "id": notificacion["id"],
        "productoId": "PT-001",
        "nombre": "Cadena 3/8",
        "stockActual": 5,
        "stockMinimo": 20,
        "fechaRegistro": "2026-10-20T14:30:00Z",
        "leida": False,
    }

    service.notificaciones.consultar_bajo_stock.assert_awaited_once_with(
        leida=None,
        desde=None,
        hasta=None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("leida", [True, False, None])
async def test_hu08_combina_filtros(service, leida):
    desde = datetime(2026, 10, 1, tzinfo=UTC)
    hasta = datetime(2026, 10, 31, tzinfo=UTC)

    await service.consultar_notificaciones_bajo_stock(
        leida=leida,
        desde=desde,
        hasta=hasta,
    )

    service.notificaciones.consultar_bajo_stock.assert_awaited_once_with(
        leida=leida,
        desde=desde,
        hasta=hasta,
    )


@pytest.mark.anyio
async def test_hu08_rechaza_rango_invalido(service):
    desde = datetime(2026, 10, 31, tzinfo=UTC)
    hasta = datetime(2026, 10, 1, tzinfo=UTC)

    with pytest.raises(DomainError) as error:
        await service.consultar_notificaciones_bajo_stock(
            desde=desde,
            hasta=hasta,
        )

    assert error.value.status_code == 422

    service.notificaciones.consultar_bajo_stock.assert_not_awaited()


@pytest.mark.anyio
async def test_hu08_rechaza_fecha_sin_zona_horaria(service):
    with pytest.raises(DomainError) as error:
        await service.consultar_notificaciones_bajo_stock(
            desde=datetime(2026, 10, 1)
        )

    assert error.value.status_code == 422


@pytest.mark.anyio
async def test_hu08_ordena_por_urgencia(service):
    service.notificaciones.consultar_bajo_stock.return_value = [
        crear_notificacion(15, 20, productoId="PT-003"),
        crear_notificacion(2, 20, productoId="PT-001"),
        crear_notificacion(5, 20, productoId="PT-002"),
        crear_notificacion(0, 0, productoId="PT-004"),
    ]

    resultado = await service.consultar_notificaciones_bajo_stock()

    assert [
        item["productoId"] for item in resultado["items"]
    ] == [
        "PT-001",
        "PT-002",
        "PT-003",
        "PT-004",
    ]


@pytest.mark.anyio
async def test_hu08_excluye_notificaciones_ajenas(service):
    service.notificaciones.consultar_bajo_stock.return_value = [
        crear_notificacion(),
        crear_notificacion(tipo="STOCK_BAJO_INSUMO"),
        crear_notificacion(destino="inventario"),
        crear_notificacion(tipo="CONDICION_URGENTE"),
    ]

    resultado = await service.consultar_notificaciones_bajo_stock()

    assert len(resultado["items"]) == 1


@pytest.mark.anyio
async def test_hu08_lista_vacia(service):
    resultado = await service.consultar_notificaciones_bajo_stock()

    assert resultado == {"items": []}


@pytest.mark.anyio
async def test_hu08_consulta_directamente_cada_vez(service):
    await service.consultar_notificaciones_bajo_stock()
    await service.consultar_notificaciones_bajo_stock()

    assert (
        service.notificaciones.consultar_bajo_stock.await_count == 2
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("stockActual", -1),
        ("stockMinimo", -1),
        ("stockActual", True),
        ("stockActual", "5"),
        ("leida", "false"),
        ("id", "uuid-invalido"),
        ("fechaRegistro", "fecha-invalida"),
    ],
)
async def test_hu08_rechaza_respuesta_invalida(
    service, campo, valor
):
    service.notificaciones.consultar_bajo_stock.return_value = [
        crear_notificacion(**{campo: valor})
    ]

    with pytest.raises(DomainError) as error:
        await service.consultar_notificaciones_bajo_stock()

    assert error.value.status_code == 503


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("externo", "esperado"),
    [
        (401, 401),
        (422, 422),
        (500, 503),
        (503, 503),
    ],
)
async def test_hu08_errores_http(service, externo, esperado):
    request = httpx.Request(
        "GET", "https://notificaciones.example.com"
    )

    service.notificaciones.consultar_bajo_stock.side_effect = (
        httpx.HTTPStatusError(
            "Error externo",
            request=request,
            response=httpx.Response(externo, request=request),
        )
    )

    with pytest.raises(DomainError) as error:
        await service.consultar_notificaciones_bajo_stock()

    assert error.value.status_code == esperado


@pytest.mark.anyio
async def test_hu08_notificaciones_no_disponible(service):
    service.notificaciones.consultar_bajo_stock.side_effect = (
        httpx.ConnectError("Servicio no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.consultar_notificaciones_bajo_stock()

    assert error.value.status_code == 503
    assert error.value.message == (
        "El módulo de Notificaciones no está disponible por el momento"
    )


@pytest.mark.anyio
async def test_hu08_marcar_como_leida(service):
    notification_id = uuid4()

    resultado = await service.marcar_notificacion_leida(
        notification_id
    )

    assert resultado == {
        "mensaje": "Notificación marcada como leída"
    }

    service.notificaciones.marcar_como_leida.assert_awaited_once_with(
        str(notification_id)
    )

    service.repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("externo", "esperado"),
    [
        (401, 401),
        (404, 404),
        (422, 422),
        (500, 503),
        (503, 503),
    ],
)
async def test_hu08_errores_al_marcar_leida(
    service, externo, esperado
):
    request = httpx.Request(
        "PATCH", "https://notificaciones.example.com"
    )

    service.notificaciones.marcar_como_leida.side_effect = (
        httpx.HTTPStatusError(
            "Error externo",
            request=request,
            response=httpx.Response(externo, request=request),
        )
    )

    with pytest.raises(DomainError) as error:
        await service.marcar_notificacion_leida(uuid4())

    assert error.value.status_code == esperado


@pytest.mark.anyio
async def test_hu08_falla_conexion_al_marcar_leida(service):
    service.notificaciones.marcar_como_leida.side_effect = (
        httpx.ConnectError("Servicio no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.marcar_notificacion_leida(uuid4())

    assert error.value.status_code == 503


@pytest.mark.anyio
async def test_hu08_cliente_consulta_paginada(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "real")
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("clave-de-prueba"),
    )

    solicitudes = []

    primera = crear_notificacion(15, 20)
    segunda = crear_notificacion(2, 20)

    def handler(request):
        solicitudes.append(request)

        assert request.method == "GET"
        assert request.url.path == "/notificaciones/estado"

        assert request.headers["X-API-Key"] == "clave-de-prueba"

        assert request.url.params["tipo"] == "STOCK_BAJO_PRODUCTO"
        assert request.url.params["leida"] == "false"
        assert request.url.params["tamano"] == "100"

        assert request.url.params["desde"] == (
            "2026-10-01T00:00:00+00:00"
        )
        assert request.url.params["hasta"] == (
            "2026-10-31T00:00:00+00:00"
        )

        pagina = int(request.url.params["pagina"])

        return httpx.Response(
            200,
            json={
                "items": [primera if pagina == 1 else segunda],
                "pagina": pagina,
                "totalPaginas": 2,
                "total": 2,
                "tamano": 100,
            },
        )

    transporte = httpx.MockTransport(handler)
    cliente_original = httpx.AsyncClient

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: cliente_original(
            transport=transporte,
            **kwargs,
        ),
    )

    cliente = NotificacionesClient()

    resultado = await cliente.consultar_bajo_stock(
        leida=False,
        desde=datetime(2026, 10, 1, tzinfo=UTC),
        hasta=datetime(2026, 10, 31, tzinfo=UTC),
    )

    assert resultado == [primera, segunda]
    assert len(solicitudes) == 2

    assert [
        solicitud.url.params["pagina"]
        for solicitud in solicitudes
    ] == ["1", "2"]


@pytest.mark.anyio
async def test_hu08_cliente_sin_filtros(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "real")
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("clave-de-prueba"),
    )

    def handler(request):
        assert request.url.params["tipo"] == "STOCK_BAJO_PRODUCTO"

        assert "leida" not in request.url.params
        assert "desde" not in request.url.params
        assert "hasta" not in request.url.params

        return httpx.Response(
            200,
            json={
                "items": [],
                "pagina": 1,
                "totalPaginas": 0,
                "total": 0,
                "tamano": 100,
            },
        )

    cliente_original = httpx.AsyncClient

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: cliente_original(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )

    resultado = await NotificacionesClient().consultar_bajo_stock()

    assert resultado == []


@pytest.mark.anyio
async def test_hu08_cliente_respuesta_invalida(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "real")
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("clave-de-prueba"),
    )

    def handler(request):
        return httpx.Response(
            200,
            json={
                "items": "listado-invalido",
                "pagina": 1,
                "totalPaginas": 1,
            },
        )

    cliente_original = httpx.AsyncClient

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: cliente_original(
            transport=httpx.MockTransport(handler),
            **kwargs,
        ),
    )

    with pytest.raises(ValueError):
        await NotificacionesClient().consultar_bajo_stock()


@pytest.mark.anyio
async def test_hu08_cliente_modo_mock(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")

    resultado = await NotificacionesClient().consultar_bajo_stock()

    assert resultado == []