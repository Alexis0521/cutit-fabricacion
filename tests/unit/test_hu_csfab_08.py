from datetime import UTC, datetime
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr, ValidationError

from app.application.schemas.notificacion_schema import (
    FiltrosNotificacionesStock,
)
from app.application.services.fabricacion_service import (
    MSG_NOTIFICACIONES_NO_DISPONIBLE,
    FabricacionService,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.infrastructure.external.notificaciones_client import (
    NOTIFICACION_STOCK_MOCK,
    NotificacionesClient,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def simular_notificaciones(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "notificaciones_base_url", "https://notificaciones.example")
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr("clave-de-prueba"))
    cliente_http = httpx.AsyncClient

    def instalar(handler):
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **kwargs: cliente_http(transport=httpx.MockTransport(handler), **kwargs),
        )

    return instalar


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


def pagina(items, numero=1, paginas=1):
    return httpx.Response(200, json={
        "items": items, "pagina": numero, "totalPaginas": paginas,
        "total": len(items) if paginas <= 1 else paginas, "tamano": 100,
    })


@pytest.mark.anyio
async def test_hu08_consultar_notificaciones_normaliza_fecha_utc(simular_notificaciones):
    alerta = crear_notificacion(fechaRegistro="2026-10-20T09:30:00-05:00")
    simular_notificaciones(lambda _: pagina([alerta]))
    resultado = await FabricacionService(Mock()).listar_notificaciones_stock(FiltrosNotificacionesStock())
    assert resultado.model_dump(mode="json") == {"items": [{
        "id": alerta["id"],
        "productoId": "PT-001",
        "nombre": "Cadena 3/8",
        "stockActual": 5,
        "stockMinimo": 20,
        "fechaRegistro": "2026-10-20T14:30:00Z",
        "leida": False,
    }]}


@pytest.mark.anyio
@pytest.mark.parametrize("leida", ["true", "false", None])
async def test_hu08_cliente_combina_filtros_y_recorre_paginas(simular_notificaciones, leida):
    solicitudes = []
    primero = crear_notificacion(15, 20, leida=leida == "true")
    segundo = crear_notificacion(2, 20, leida=leida == "true")

    def handler(request):
        solicitudes.append(request)
        assert request.method == "GET"
        assert request.url.path == "/notificaciones/estado"
        assert request.headers["X-API-Key"] == "clave-de-prueba"
        params = request.url.params
        assert params["tipo"] == "STOCK_BAJO_PRODUCTO"
        assert params.get("leida") == leida
        assert params["tamano"] == "100"
        assert params["desde"] == "2026-10-01T00:00:00+00:00"
        assert params["hasta"] == "2026-10-31T00:00:00+00:00"
        numero = int(params["pagina"])
        return pagina([primero if numero == 1 else segundo], numero, 2)

    simular_notificaciones(handler)
    filtros = FiltrosNotificacionesStock(
        leida=leida,
        desde=datetime(2026, 10, 1, tzinfo=UTC),
        hasta=datetime(2026, 10, 31, tzinfo=UTC),
    )
    resultado = await NotificacionesClient().listar_bajo_stock(filtros)
    assert [str(item.id) for item in resultado] == [primero["id"], segundo["id"]]
    assert [solicitud.url.params["pagina"] for solicitud in solicitudes] == ["1", "2"]


@pytest.mark.anyio
async def test_hu08_rechaza_rango_invertido_antes_de_consultar(simular_notificaciones):
    def inesperada(_):
        pytest.fail("La validacion del rango debe preceder a la consulta externa")

    simular_notificaciones(inesperada)
    filtros = FiltrosNotificacionesStock(desde="2026-10-31T00:00:00Z", hasta="2026-10-01T00:00:00Z")
    with pytest.raises(DomainError) as error:
        await FabricacionService(Mock()).listar_notificaciones_stock(filtros)
    assert error.value.status_code == 422


@pytest.mark.anyio
async def test_hu08_ordena_por_urgencia_y_excluye_notificaciones_ajenas(simular_notificaciones):
    simular_notificaciones(lambda _: pagina([
        crear_notificacion(15, 20, productoId="PT-003"),
        crear_notificacion(2, 20, productoId="PT-001"),
        crear_notificacion(5, 20, productoId="PT-002"),
        crear_notificacion(0, 20, tipo="STOCK_BAJO_INSUMO"),
        crear_notificacion(0, 20, destino="inventario"),
        crear_notificacion(0, 20, tipo="CONDICION_URGENTE"),
    ]))
    resultado = await FabricacionService(Mock()).listar_notificaciones_stock(FiltrosNotificacionesStock())
    assert [item.productoId for item in resultado.items] == ["PT-001", "PT-002", "PT-003"]


@pytest.mark.anyio
async def test_hu08_sin_filtros_consulta_directamente_cada_vez(simular_notificaciones):
    solicitudes = []

    def handler(request):
        solicitudes.append(request)
        assert request.url.params["tipo"] == "STOCK_BAJO_PRODUCTO"
        assert not {"desde", "hasta", "leida"}.intersection(request.url.params)
        return pagina([], paginas=0)

    simular_notificaciones(handler)
    service = FabricacionService(Mock())
    for _ in range(2):
        resultado = await service.listar_notificaciones_stock(FiltrosNotificacionesStock())
        assert resultado.model_dump() == {"items": []}
    assert len(solicitudes) == 2


@pytest.mark.anyio
@pytest.mark.parametrize(("campo", "valor"), [
    ("stockActual", -1), ("stockMinimo", -1), ("stockMinimo", 0), ("stockActual", True),
    ("stockActual", "5"), ("leida", "false"), ("id", "uuid-invalido"),
    ("fechaRegistro", "fecha-invalida"), ("fechaRegistro", "2026-10-20T14:30:00"),
    ("productoId", "  "), ("nombre", "  "),
])
async def test_hu08_rechaza_respuesta_invalida(simular_notificaciones, campo, valor):
    simular_notificaciones(lambda _: pagina([crear_notificacion(**{campo: valor})]))
    with pytest.raises(DomainError) as error:
        await FabricacionService(Mock()).listar_notificaciones_stock(FiltrosNotificacionesStock())
    assert error.value.status_code == 503


@pytest.mark.anyio
@pytest.mark.parametrize("estado", [401, 422, 500, 503, None])
async def test_hu08_traduce_fallo_externo_sin_confundirlo_con_jwt_o_filtros(
    simular_notificaciones, estado,
):
    def handler(request):
        if estado is None:
            raise httpx.ConnectError("Servicio no disponible", request=request)
        return httpx.Response(estado)

    simular_notificaciones(handler)
    with pytest.raises(DomainError) as error:
        await FabricacionService(Mock()).listar_notificaciones_stock(FiltrosNotificacionesStock())
    assert error.value.status_code == 503
    assert error.value.message == MSG_NOTIFICACIONES_NO_DISPONIBLE


@pytest.mark.anyio
async def test_hu08_cliente_rechaza_esquema_de_pagina_invalido(simular_notificaciones):
    simular_notificaciones(lambda _: pagina("listado-invalido"))
    with pytest.raises(ValidationError):
        await NotificacionesClient().listar_bajo_stock(FiltrosNotificacionesStock())


@pytest.mark.anyio
async def test_hu08_cliente_mock_comparte_uuid_con_hu09(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")
    cliente = NotificacionesClient()
    resultado = await cliente.listar_bajo_stock(FiltrosNotificacionesStock())
    assert resultado == [NOTIFICACION_STOCK_MOCK]
    assert await cliente.obtener_estado(resultado[0].id) == resultado[0]
