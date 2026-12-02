import json
from datetime import UTC, datetime

import httpx
import pytest

from app.core.config import settings
from app.infrastructure.external.inventario_client import InventarioClient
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
async def test_inventario_salida_envia_articulos_y_cantidades_calculadas(
    install_http_handler,
):
    captured = []

    def handler(request):
        captured.append(request)
        return httpx.Response(201, json={})

    install_http_handler(handler)
    formula = {
        "items": [
            {"codigo": "MP-1", "cantidad": 2},
            {"codigo": "MP-2", "cantidad": 0.25},
        ]
    }

    await InventarioClient().descontar("ORD-000123", formula, 4)

    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == "/inventario/salidas/fabricacion"
    assert "Idempotency-Key" not in request.headers
    payload = request.read()
    body = json.loads(payload)
    assert body == {
        "referenciaFabricacion": "ORD-000123",
        "fecha": datetime.now(UTC).date().isoformat(),
        "articulos": [
            {"codigo": "MP-1", "cantidad": 8},
            {"codigo": "MP-2", "cantidad": 1},
        ],
    }


@pytest.mark.anyio
async def test_inventario_salida_respeta_limite_de_articulos(install_http_handler):
    requests = []
    install_http_handler(
        lambda request: requests.append(request) or httpx.Response(201)
    )
    formula = {
        "items": [
            {"codigo": f"MP-{index}", "cantidad": 1}
            for index in range(51)
        ]
    }

    with pytest.raises(ValueError, match="entre 1 y 50"):
        await InventarioClient().descontar("ORD-000123", formula, 1)

    assert requests == []


@pytest.mark.anyio
async def test_inventario_no_acepta_respuesta_de_salida_distinta_de_201(
    install_http_handler,
):
    install_http_handler(lambda request: httpx.Response(200))

    with pytest.raises(httpx.HTTPStatusError):
        await InventarioClient().descontar(
            "ORD-000123",
            {"items": [{"codigo": "MP-1", "cantidad": 1}]},
            1,
        )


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
    await InventarioClient().descontar("ORD-1", {"items": []}, 1)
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


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("referencia", "formula", "cantidad", "mensaje"),
    [
        ("", {"items": [{"codigo": "MP-1", "cantidad": 1}]}, 1, "1 a 30"),
        ("ORD-1", None, 1, "fórmula"),
        ("ORD-1", {}, 1, "lista de artículos"),
        ("ORD-1", {"items": ["MP-1"]}, 1, "artículo inválido"),
        ("ORD-1", {"items": [{"codigo": "", "cantidad": 1}]}, 1, "artículo inválido"),
        ("ORD-1", {"items": [{"codigo": "MP-1", "cantidad": True}]}, 1, "artículo inválido"),
        ("ORD-1", {"items": [{"codigo": "MP-1", "cantidad": -1}]}, 1, "artículo inválido"),
    ],
)
async def test_inventario_salida_valida_referencia_formula_y_articulos(
    monkeypatch,
    referencia,
    formula,
    cantidad,
    mensaje,
):
    monkeypatch.setattr(settings, "external_mode", "http")

    with pytest.raises((TypeError, ValueError), match=mensaje):
        await InventarioClient().descontar(referencia, formula, cantidad)
