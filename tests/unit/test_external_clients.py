import json
from datetime import date

import httpx
import pytest

from app.core.config import settings
from app.infrastructure.external.inventario_client import (
    InventarioClient,
    InventarioNoConfirmoError,
)
from app.infrastructure.external.materiales_client import MaterialesClient
from app.infrastructure.external.notificaciones_client import NotificacionesClient


@pytest.fixture
def install_http_handler(monkeypatch):
    def install(handler):
        async_client = httpx.AsyncClient
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx,
            "AsyncClient",
            lambda **kwargs: async_client(transport=transport, **kwargs),
        )
        monkeypatch.setattr(settings, "external_mode", "http")

    return install


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_materiales_consulta_material_y_formula_en_rutas_separadas(
    install_http_handler,
):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={"id": "FORM-1", "estado": "APROBADA", "version": "1"},
        )

    install_http_handler(handler)
    client = MaterialesClient()

    material = await client.obtener_material("MAT-1")
    formula = await client.obtener_formula("FORM-1")

    assert material["id"] == "FORM-1"
    assert formula["estado"] == "APROBADA"
    assert [request.url.path for request in requests] == [
        "/materiales/MAT-1",
        "/formulas/FORM-1",
    ]


@pytest.mark.anyio
async def test_materiales_rechaza_respuesta_no_objeto(install_http_handler):
    install_http_handler(lambda request: httpx.Response(200, json=[]))

    with pytest.raises(TypeError, match="respuesta inválida"):
        await MaterialesClient().obtener_material("MAT-1")


@pytest.mark.anyio
async def test_inventario_consulta_ambos_catalogos_con_buscar(
    install_http_handler,
):
    requests = []

    def handler(request):
        requests.append(request)
        if request.url.path.endswith("materias-primas"):
            return httpx.Response(
                200,
                json=[{
                    "codigo": "MP-1",
                    "unidadMedida": "g",
                    "existencias": 250,
                }],
            )
        return httpx.Response(200, json=[])

    install_http_handler(handler)

    result = await InventarioClient().consultar_disponibilidad("MP-1")

    assert result == {"disponible": 250, "unidadMedida": "g"}
    assert [request.url.path for request in requests] == [
        "/inventario/materias-primas",
        "/inventario/articulos-terceros",
    ]
    assert all(request.url.params["Buscar"] == "MP-1" for request in requests)


@pytest.mark.anyio
async def test_inventario_consulta_articulo_tercero_sin_inventar_unidad(
    install_http_handler,
):
    def handler(request):
        if request.url.path.endswith("articulos-terceros"):
            return httpx.Response(
                200,
                json=[{"codigo": "TER-1", "existencias": 4}],
            )
        return httpx.Response(200, json=[])

    install_http_handler(handler)

    assert await InventarioClient().consultar_disponibilidad("TER-1") == {
        "disponible": 4
    }


@pytest.mark.anyio
async def test_notificaciones_expone_error_http(install_http_handler):
    install_http_handler(lambda request: httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        await NotificacionesClient().notificar("evento", {})


@pytest.mark.anyio
async def test_clientes_en_modo_mock(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")

    assert await InventarioClient().consultar_disponibilidad("MP-1") == {
        "disponible": 10000,
        "unidadMedida": "g",
    }
    await InventarioClient().registrar_cierre_fabricacion(
        "ORD-1", "Cadena", "MAT-1", 1, date(2026, 10, 20), []
    )
    assert await MaterialesClient().obtener_material("MAT-1") == {
        "id": "MAT-1",
        "estado": "ACTIVO",
    }
    formula = await MaterialesClient().obtener_formula("MAT-1")
    assert formula["estado"] == "APROBADA"
    await NotificacionesClient().notificar("evento", {})


@pytest.mark.anyio
async def test_inventario_rechaza_respuesta_que_no_es_lista(install_http_handler):
    install_http_handler(lambda request: httpx.Response(200, json={"codigo": "MP-1"}))

    with pytest.raises(TypeError, match="lista de artículos"):
        await InventarioClient().consultar_disponibilidad("MP-1")


@pytest.mark.anyio
async def test_inventario_rechaza_codigo_repetido_en_catalogos(install_http_handler):
    install_http_handler(
        lambda request: httpx.Response(
            200,
            json=[{"codigo": "MP-1", "existencias": 10}],
        )
    )

    with pytest.raises(ValueError, match="más de un tipo"):
        await InventarioClient().consultar_disponibilidad("MP-1")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("existencias", "unidad"),
    [
        (True, "g"),
        (-1, "g"),
        ("10", "g"),
        (10, ""),
        (10, 123),
    ],
)
async def test_inventario_rechaza_existencias_o_unidad_invalidas(
    install_http_handler,
    existencias,
    unidad,
):
    def handler(request):
        if request.url.path.endswith("materias-primas"):
            return httpx.Response(
                200,
                json=[{
                    "codigo": "MP-1",
                    "existencias": existencias,
                    "unidadMedida": unidad,
                }],
            )
        return httpx.Response(200, json=[])

    install_http_handler(handler)

    with pytest.raises(ValueError):
        await InventarioClient().consultar_disponibilidad("MP-1")


# ------------------------------------------------ POST /inventario (HU_CSFAB_02)

CIERRE = {
    "referencia_fabricacion": "ORD-000123",
    "tipo_producto": "Cadena",
    "referencia_producto": "CAD-3/8-050",
    "cantidad_producida": 20,
    "fecha_cierre": date(2026, 10, 20),
    "insumos_terceros": [{"tipo": "Motosierra", "cantidad": 20}],
}


@pytest.mark.anyio
async def test_inventario_cierre_envia_post_inventario_con_producto_e_insumos(
    install_http_handler,
):
    capturadas = []

    def handler(request):
        capturadas.append(request)
        return httpx.Response(201, json={"confirmado": True})

    install_http_handler(handler)

    await InventarioClient().registrar_cierre_fabricacion(**CIERRE)

    assert len(capturadas) == 1
    request = capturadas[0]
    assert request.method == "POST"
    assert request.url.path == "/inventario"
    assert json.loads(request.read()) == {
        "referenciaFabricacion": "ORD-000123",
        "tipoProducto": "Cadena",
        "referenciaProducto": "CAD-3/8-050",
        "cantidad": 20,
        "fecha": "2026-10-20",
        "insumosTerceros": [{"tipo": "Motosierra", "cantidad": 20}],
    }


@pytest.mark.anyio
async def test_inventario_cierre_envia_la_api_key_configurada(install_http_handler, monkeypatch):
    capturadas = []
    install_http_handler(lambda request: capturadas.append(request) or httpx.Response(200))
    monkeypatch.setattr(settings, "inventario_api_key", "clave-de-prueba")
    monkeypatch.setattr(settings, "inventario_api_key_header", "X-API-Key")

    await InventarioClient().registrar_cierre_fabricacion(**CIERRE)

    assert capturadas[0].headers["X-API-Key"] == "clave-de-prueba"


@pytest.mark.anyio
async def test_inventario_cierre_sin_api_key_no_envia_cabecera(install_http_handler, monkeypatch):
    capturadas = []
    install_http_handler(lambda request: capturadas.append(request) or httpx.Response(200))
    monkeypatch.setattr(settings, "inventario_api_key", "")

    await InventarioClient().registrar_cierre_fabricacion(**CIERRE)

    assert "X-API-Key" not in capturadas[0].headers


@pytest.mark.anyio
async def test_inventario_consulta_tambien_envia_la_api_key(install_http_handler, monkeypatch):
    capturadas = []
    install_http_handler(
        lambda request: capturadas.append(request) or httpx.Response(200, json=[])
    )
    monkeypatch.setattr(settings, "inventario_api_key", "clave-de-prueba")

    await InventarioClient().consultar_disponibilidad("MP-1")

    assert all(r.headers["X-API-Key"] == "clave-de-prueba" for r in capturadas)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 201])
async def test_inventario_cierre_confirma_con_200_o_201(install_http_handler, status):
    install_http_handler(lambda request: httpx.Response(status))

    await InventarioClient().registrar_cierre_fabricacion(**CIERRE)


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 404, 409, 422, 500, 503])
async def test_inventario_cierre_error_http_no_confirma(install_http_handler, status):
    install_http_handler(lambda request: httpx.Response(status))

    with pytest.raises(httpx.HTTPStatusError):
        await InventarioClient().registrar_cierre_fabricacion(**CIERRE)


@pytest.mark.anyio
async def test_inventario_cierre_204_no_es_confirmacion(install_http_handler):
    install_http_handler(lambda request: httpx.Response(204))

    with pytest.raises(InventarioNoConfirmoError, match="204"):
        await InventarioClient().registrar_cierre_fabricacion(**CIERRE)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cuerpo",
    [{"errores": ["MP-1 sin existencias"]}, {"confirmado": False}],
)
async def test_inventario_cierre_con_operaciones_sin_confirmar(install_http_handler, cuerpo):
    install_http_handler(lambda request: httpx.Response(201, json=cuerpo))

    with pytest.raises(InventarioNoConfirmoError, match="sin confirmar"):
        await InventarioClient().registrar_cierre_fabricacion(**CIERRE)


@pytest.mark.anyio
async def test_inventario_cierre_acepta_cuerpo_que_no_es_objeto_json(install_http_handler):
    install_http_handler(lambda request: httpx.Response(201, json=["ok"]))

    await InventarioClient().registrar_cierre_fabricacion(**CIERRE)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("sin conexión"), httpx.ReadTimeout("timeout")],
)
async def test_inventario_cierre_sin_respuesta_propaga_error_de_red(install_http_handler, error):
    def handler(request):
        raise error

    install_http_handler(handler)

    with pytest.raises(httpx.HTTPError):
        await InventarioClient().registrar_cierre_fabricacion(**CIERRE)

