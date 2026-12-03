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
    await InventarioClient().registrar_ingreso_fabricacion(
        "ORD-1", "PT-00001", 1, date(2026, 10, 20)
    )
    assert await InventarioClient().registrar_salida_fabricacion(
        "ORD-1", date(2026, 10, 20), [{"codigo": "MP-00001", "cantidad": 1}]
    ) == []
    assert await InventarioClient().resolver_codigo_articulo_tercero("Motosierra") == "AT-00001"
    assert await MaterialesClient().obtener_material("MAT-1") == {
        "id": "MAT-1",
        "estado": "ACTIVO",
    }
    formula = await MaterialesClient().obtener_formula("MAT-1")
    assert formula["estado"] == "APROBADA"
    await NotificacionesClient().notificar("evento", {})


# ------------------------------------------------ GET /inventario/articulos/{codigo}

ARTICULO = {
    "codigo": "MP-00001",
    "nombre": "Acero templado",
    "tipo": "MATERIA_PRIMA",
    "unidadMedida": "kg",
    "existencias": 250,
    "umbralMinimo": 10,
    "estadoExistencias": "Normal",
}


@pytest.mark.anyio
async def test_inventario_consulta_el_articulo_por_codigo(install_http_handler, monkeypatch):
    capturadas = []

    def handler(request):
        capturadas.append(request)
        return httpx.Response(200, json=ARTICULO)

    install_http_handler(handler)
    monkeypatch.setattr(settings, "inventario_api_key", "clave-de-prueba")

    result = await InventarioClient().consultar_disponibilidad("MP-00001")

    assert result == {"disponible": 250, "unidadMedida": "kg"}
    assert len(capturadas) == 1
    assert (capturadas[0].method, capturadas[0].url.path) == (
        "GET",
        "/inventario/articulos/MP-00001",
    )
    assert capturadas[0].headers["X-API-Key"] == "clave-de-prueba"


@pytest.mark.anyio
async def test_inventario_codifica_el_codigo_en_la_ruta(install_http_handler):
    capturadas = []
    install_http_handler(
        lambda request: capturadas.append(request) or httpx.Response(200, json=ARTICULO)
    )

    await InventarioClient().consultar_disponibilidad("MP/1")

    assert capturadas[0].url.raw_path.decode() == "/inventario/articulos/MP%2F1"


@pytest.mark.anyio
async def test_inventario_articulo_de_terceros_no_inventa_unidad(install_http_handler):
    articulo = {**ARTICULO, "codigo": "AT-00001", "unidadMedida": None, "existencias": 4}
    install_http_handler(lambda request: httpx.Response(200, json=articulo))

    assert await InventarioClient().consultar_disponibilidad("AT-00001") == {"disponible": 4}


@pytest.mark.anyio
async def test_inventario_articulo_inexistente_responde_404(install_http_handler):
    install_http_handler(lambda request: httpx.Response(404))

    with pytest.raises(httpx.HTTPStatusError) as error:
        await InventarioClient().consultar_disponibilidad("MP-99999")

    assert error.value.response.status_code == 404


@pytest.mark.anyio
async def test_inventario_rechaza_respuesta_que_no_es_un_articulo(install_http_handler):
    install_http_handler(lambda request: httpx.Response(200, json=[ARTICULO]))

    with pytest.raises(TypeError, match="artículo inválido"):
        await InventarioClient().consultar_disponibilidad("MP-00001")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("existencias", "unidad"),
    [(True, "g"), (-1, "g"), ("10", "g"), (10, ""), (10, 123)],
)
async def test_inventario_rechaza_existencias_o_unidad_invalidas(
    install_http_handler, existencias, unidad
):
    articulo = {**ARTICULO, "existencias": existencias, "unidadMedida": unidad}
    install_http_handler(lambda request: httpx.Response(200, json=articulo))

    with pytest.raises(ValueError):
        await InventarioClient().consultar_disponibilidad("MP-00001")


# ------------------------------------- POST /inventario/ingresos/fabricacion (HU_CSFAB_02)


@pytest.mark.anyio
async def test_ingreso_envia_el_producto_terminado_con_el_formato_de_inventario(
    install_http_handler, monkeypatch
):
    capturadas = []

    def handler(request):
        capturadas.append(request)
        return httpx.Response(201, json={"mensaje": "Ingreso registrado: 20 de PT-00001"})

    install_http_handler(handler)
    monkeypatch.setattr(settings, "inventario_api_key", "clave-de-prueba")
    monkeypatch.setattr(settings, "inventario_api_key_header", "X-API-Key")

    await InventarioClient().registrar_ingreso_fabricacion(
        "ORD-000123", "PT-00001", 20, date(2026, 10, 20)
    )

    assert len(capturadas) == 1
    request = capturadas[0]
    assert (request.method, request.url.path) == ("POST", "/inventario/ingresos/fabricacion")
    assert request.headers["X-API-Key"] == "clave-de-prueba"
    assert json.loads(request.read()) == {
        "codigo": "PT-00001",
        "cantidad": 20,
        "fecha": "20/10/2026",
        "referenciaFabricacion": "ORD-000123",
    }


@pytest.mark.anyio
async def test_sin_api_key_no_se_envia_la_cabecera(install_http_handler, monkeypatch):
    capturadas = []
    install_http_handler(lambda request: capturadas.append(request) or httpx.Response(201))
    monkeypatch.setattr(settings, "inventario_api_key", "")

    await InventarioClient().registrar_ingreso_fabricacion("ORD-1", "PT-00001", 1, date(2026, 10, 20))

    assert "X-API-Key" not in capturadas[0].headers


@pytest.mark.anyio
@pytest.mark.parametrize("status", [200, 201])
async def test_ingreso_confirma_con_200_o_201(install_http_handler, status):
    install_http_handler(lambda request: httpx.Response(status))

    await InventarioClient().registrar_ingreso_fabricacion("ORD-1", "PT-00001", 1, date(2026, 10, 20))


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 401, 404, 429, 500, 503])
async def test_ingreso_con_error_http_no_se_confirma(install_http_handler, status):
    install_http_handler(lambda request: httpx.Response(status, json={"mensaje": "error"}))

    with pytest.raises(httpx.HTTPStatusError):
        await InventarioClient().registrar_ingreso_fabricacion(
            "ORD-1", "PT-00001", 1, date(2026, 10, 20)
        )


@pytest.mark.anyio
async def test_ingreso_con_204_no_es_confirmacion(install_http_handler):
    install_http_handler(lambda request: httpx.Response(204))

    with pytest.raises(InventarioNoConfirmoError, match="204"):
        await InventarioClient().registrar_ingreso_fabricacion(
            "ORD-1", "PT-00001", 1, date(2026, 10, 20)
        )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error", [httpx.ConnectError("sin conexión"), httpx.ReadTimeout("tiempo agotado")]
)
async def test_ingreso_sin_respuesta_propaga_el_error_de_red(install_http_handler, error):
    def handler(request):
        raise error

    install_http_handler(handler)

    with pytest.raises(httpx.HTTPError):
        await InventarioClient().registrar_ingreso_fabricacion(
            "ORD-1", "PT-00001", 1, date(2026, 10, 20)
        )


# ------------------------------------- POST /inventario/salidas/fabricacion (HU_CSFAB_02)

LINEAS = [
    {"codigo": "MP-00001", "cantidad": 50},
    {"codigo": "MP-00002", "cantidad": 7.5},
]


@pytest.mark.anyio
async def test_salida_envia_las_lineas_de_descuento(install_http_handler):
    capturadas = []

    def handler(request):
        capturadas.append(request)
        return httpx.Response(201, json={"mensaje": "Salida registrada", "lineasRechazadas": []})

    install_http_handler(handler)

    rechazadas = await InventarioClient().registrar_salida_fabricacion(
        "ORD-000123", date(2026, 10, 20), LINEAS
    )

    assert rechazadas == []
    request = capturadas[0]
    assert (request.method, request.url.path) == ("POST", "/inventario/salidas/fabricacion")
    assert json.loads(request.read()) == {
        "referenciaFabricacion": "ORD-000123",
        "fecha": "20/10/2026",
        "lineas": LINEAS,
    }


@pytest.mark.anyio
async def test_salida_devuelve_las_lineas_rechazadas(install_http_handler):
    install_http_handler(
        lambda request: httpx.Response(
            201,
            json={"mensaje": "Salida parcial", "lineasRechazadas": ["MP-00002: sin existencias"]},
        )
    )

    rechazadas = await InventarioClient().registrar_salida_fabricacion(
        "ORD-1", date(2026, 10, 20), LINEAS
    )

    assert rechazadas == ["MP-00002: sin existencias"]


@pytest.mark.anyio
@pytest.mark.parametrize("cuerpo", [["ok"], {"mensaje": "ok"}, {"lineasRechazadas": None}])
async def test_salida_con_cuerpo_sin_lineas_rechazadas_se_toma_como_completa(
    install_http_handler, cuerpo
):
    install_http_handler(lambda request: httpx.Response(201, json=cuerpo))

    assert await InventarioClient().registrar_salida_fabricacion(
        "ORD-1", date(2026, 10, 20), LINEAS
    ) == []


@pytest.mark.anyio
async def test_salida_con_cuerpo_vacio_se_toma_como_completa(install_http_handler):
    install_http_handler(lambda request: httpx.Response(201))

    assert await InventarioClient().registrar_salida_fabricacion(
        "ORD-1", date(2026, 10, 20), LINEAS
    ) == []


@pytest.mark.anyio
@pytest.mark.parametrize("status", [400, 401, 429, 500, 503])
async def test_salida_con_error_http_no_se_confirma(install_http_handler, status):
    install_http_handler(lambda request: httpx.Response(status, json={"mensaje": "error"}))

    with pytest.raises(httpx.HTTPStatusError):
        await InventarioClient().registrar_salida_fabricacion("ORD-1", date(2026, 10, 20), LINEAS)


@pytest.mark.anyio
async def test_salida_con_204_no_es_confirmacion(install_http_handler):
    install_http_handler(lambda request: httpx.Response(204))

    with pytest.raises(InventarioNoConfirmoError, match="204"):
        await InventarioClient().registrar_salida_fabricacion("ORD-1", date(2026, 10, 20), LINEAS)


@pytest.mark.anyio
async def test_salida_sin_respuesta_propaga_el_error_de_red(install_http_handler):
    def handler(request):
        raise httpx.ConnectError("sin conexión")

    install_http_handler(handler)

    with pytest.raises(httpx.HTTPError):
        await InventarioClient().registrar_salida_fabricacion("ORD-1", date(2026, 10, 20), LINEAS)


# ------------------------------------------- código de artículos de terceros (AT-00000)


@pytest.mark.anyio
async def test_tercero_que_ya_es_un_codigo_no_consulta_inventario(install_http_handler):
    capturadas = []
    install_http_handler(lambda request: capturadas.append(request) or httpx.Response(500))

    assert await InventarioClient().resolver_codigo_articulo_tercero("AT-00007") == "AT-00007"
    assert capturadas == []


@pytest.mark.anyio
async def test_tercero_se_resuelve_por_nombre_exacto_en_existencias(install_http_handler):
    capturadas = []

    def handler(request):
        capturadas.append(request)
        return httpx.Response(
            200,
            json={
                "mensaje": "ok",
                "articulos": [
                    {"codigo": "AT-00002", "nombre": "Motosierra Pro"},
                    {"codigo": "MP-00009", "nombre": "Motosierra"},
                    {"codigo": "AT-00001", "nombre": " motosierra "},
                ],
                "pagina": 1,
                "totalPaginas": 1,
            },
        )

    install_http_handler(handler)

    codigo = await InventarioClient().resolver_codigo_articulo_tercero("Motosierra")

    assert codigo == "AT-00001"
    assert capturadas[0].url.path == "/inventario/existencias"
    assert capturadas[0].url.params["criterio"] == "Motosierra"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "cuerpo",
    [
        {"articulos": []},
        {"articulos": [{"codigo": "AT-00002", "nombre": "Otra cosa"}]},
        {
            "articulos": [
                {"codigo": "AT-00001", "nombre": "Motosierra"},
                {"codigo": "AT-00002", "nombre": "motosierra"},
            ]
        },
        {"articulos": "no es lista"},
        ["no es objeto"],
    ],
)
async def test_tercero_sin_una_unica_coincidencia_no_se_identifica(install_http_handler, cuerpo):
    install_http_handler(lambda request: httpx.Response(200, json=cuerpo))

    with pytest.raises(InventarioNoConfirmoError, match="Motosierra"):
        await InventarioClient().resolver_codigo_articulo_tercero("Motosierra")


@pytest.mark.anyio
async def test_tercero_con_error_http_se_propaga(install_http_handler):
    install_http_handler(lambda request: httpx.Response(503))

    with pytest.raises(httpx.HTTPStatusError):
        await InventarioClient().resolver_codigo_articulo_tercero("Motosierra")
