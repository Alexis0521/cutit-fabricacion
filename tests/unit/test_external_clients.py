import json
import os
from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import SecretStr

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
    install_http_handler, monkeypatch,
):
    monkeypatch.setenv("MATERIALES_API_KEY", "materiales-key")
    monkeypatch.setattr(settings, "materiales_api_key", type(settings)().materiales_api_key)
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(
            200,
            json=(
                {"materialId": "MAT-1"}
                if request.url.path.startswith("/materiales/")
                else {"formulaId": "FORM-1", "estado": "APROBADA", "version": 1}
            ),
        )

    install_http_handler(handler)
    client = MaterialesClient()

    material = await client.obtener_material("MAT-1")
    formula = await client.obtener_formula("FORM-1")

    assert material["materialId"] == "MAT-1"
    assert all(request.headers["X-API-Key"] == "materiales-key" for request in requests)
    assert formula["estado"] == "APROBADA"
    assert [request.url.path for request in requests] == [
        "/materiales/MAT-1",
        "/formulas/FORM-1",
    ]


@pytest.mark.anyio
async def test_materiales_rechaza_respuesta_no_objeto(install_http_handler, monkeypatch):
    monkeypatch.setattr(settings, "materiales_api_key", SecretStr("key"))
    install_http_handler(lambda request: httpx.Response(200, json=[]))

    with pytest.raises(TypeError, match="respuesta"):
        await MaterialesClient().obtener_material("MAT-1")


@pytest.mark.anyio
async def test_materiales_busca_formulas_en_todas_las_paginas(install_http_handler, monkeypatch):
    monkeypatch.setattr(settings, "materiales_api_key", SecretStr("key"))
    paginas = []

    def handler(request):
        assert request.url.path == "/formulas"
        assert request.url.params["buscar"] == "CAD-3/8-050"
        assert request.headers["X-API-Key"] == "key"
        pagina = int(request.url.params["pagina"])
        paginas.append(pagina)
        return httpx.Response(
            200,
            json={
                "pagina": pagina,
                "totalPaginas": 2,
                "formulas": [{"formulaId": f"form-{pagina:03d}"}],
            },
        )

    install_http_handler(handler)
    assert await MaterialesClient().buscar_formulas("CAD-3/8-050") == [
        {"formulaId": "form-001"},
        {"formulaId": "form-002"},
    ]
    assert paginas == [1, 2]


@pytest.fixture
def inventario_http(install_http_handler, monkeypatch):
    monkeypatch.setattr(settings, "inventario_api_key", SecretStr("inventario-key"))
    return install_http_handler


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("codigo", "tipo", "unidad"),
    [("MP-00001", "MATERIA_PRIMA", "g"), ("AT-00001", "ARTICULO_TERCEROS", None)],
)
async def test_inventario_consulta_ficha_por_codigo(inventario_http, codigo, tipo, unidad):
    def responder(request):
        assert request.method == "GET"
        assert request.url.path == f"/inventario/articulos/{codigo}"
        assert request.headers["X-API-Key"] == "inventario-key"
        return httpx.Response(
            200,
            json={"codigo": codigo, "tipo": tipo, "unidadMedida": unidad, "existencias": 10.25},
        )

    inventario_http(responder)
    assert await InventarioClient().consultar_disponibilidad(codigo) == {
        "disponible": Decimal("10.25"), "tipo": tipo, "unidadMedida": unidad,
    }


@pytest.mark.anyio
async def test_inventario_envia_ingreso_y_salida_segun_openapi(inventario_http):
    def responder(request):
        assert request.method == "POST"
        assert request.headers["X-API-Key"] == "inventario-key"
        datos = json.loads(request.content)
        assert datos.pop("referenciaFabricacion") == "ORD-000123"
        assert datos.pop("fecha") == "02/12/2026"
        if request.url.path == "/inventario/ingresos/fabricacion":
            assert datos == {"codigo": "PT-00001", "cantidad": "3"}
            return httpx.Response(201, json={"mensaje": "Registrado"})
        assert request.url.path == "/inventario/salidas/fabricacion"
        assert datos == {"lineas": lineas}
        return httpx.Response(201, json={"lineasRechazadas": ["Línea 2: stock insuficiente"]})

    inventario_http(responder)
    client = InventarioClient()
    fecha = date(2026, 12, 2)
    lineas = [{"codigo": "MP-00001", "cantidad": "1.5"}, {"codigo": "AT-00001", "cantidad": "1"}]
    assert await client.ingresar("ORD-000123", fecha, "PT-00001", 3)
    assert await client.descontar("ORD-000123", fecha, lineas) == (
        lineas[1:], ["Línea 2: stock insuficiente"],
    )


@pytest.mark.anyio
@pytest.mark.parametrize("respuesta", [{}, {"lineasRechazadas": ["Rechazada"]},
                                     {"lineasRechazadas": ["Línea 3: inválida"]}])
async def test_inventario_rechaza_resultado_ambiguo(inventario_http, respuesta):
    inventario_http(lambda _: httpx.Response(201, json=respuesta))
    with pytest.raises((TypeError, ValueError)):
        await InventarioClient().descontar(
            "ORD-000123", date(2026, 12, 2), [{"codigo": "MP-00001", "cantidad": "1"}]
        )


@pytest.mark.anyio
async def test_notificaciones_expone_error_http(install_http_handler, monkeypatch):
    install_http_handler(lambda request: httpx.Response(503))
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("test-notifications-key"),
    )

    with pytest.raises(httpx.HTTPStatusError):
        await NotificacionesClient().notificar("COND-1", "Condición urgente")


@pytest.mark.anyio
async def test_clientes_en_modo_mock(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")

    assert await InventarioClient().consultar_disponibilidad("MP-1") == {
        "disponible": 10000,
    }
    assert await InventarioClient().descontar("ORD-1", date(2026, 12, 2), []) == ([], [])
    assert await MaterialesClient().obtener_material("MAT-1") == {
        "id": "MAT-1",
        "estado": "ACTIVO",
    }
    formula = await MaterialesClient().obtener_formula("MAT-1")
    assert formula["estado"] == "APROBADA"
    await NotificacionesClient().notificar("COND-1", "Condición urgente")


@pytest.mark.anyio
@pytest.mark.parametrize("cambios", [
    {"existencias": -1}, {"existencias": "NaN"}, {"existencias": True},
    {"unidadMedida": None}, {"codigo": "MP-00002"}, {"tipo": "desconocido"},
])
async def test_inventario_rechaza_ficha_invalida(inventario_http, cambios):
    inventario_http(lambda _: httpx.Response(200, json={
        "codigo": "MP-00001", "tipo": "MATERIA_PRIMA", "existencias": 1,
        "unidadMedida": "g", **cambios,
    }))
    with pytest.raises(ValueError):
        await InventarioClient().consultar_disponibilidad("MP-00001")


@pytest.mark.anyio
async def test_notificaciones_envia_condicion_urgente_con_api_key(install_http_handler, monkeypatch):
    captured = []
    install_http_handler(
        lambda request: captured.append(request)
        or httpx.Response(201, json={"id": "notification-id", "mensaje": "registrada"})
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_base_url",
        "https://3-147-227-180.sslip.io/",
    )

    response = await NotificacionesClient().notificar(
        "COND-01",
        "Parada de línea",
    )

    request = captured[0]
    assert request.method == "POST"
    assert str(request.url) == "https://3-147-227-180.sslip.io/notificaciones"
    assert request.url.path == "/notificaciones"
    assert request.headers["X-API-Key"] == "fabricacion-api-key"
    assert json.loads(request.read()) == {
        "tipo": "CONDICION_URGENTE",
        "evento": "DETECTADA",
        "codigoCondicion": "COND-01",
        "descripcion": "Parada de línea",
    }
    assert response == {"id": "notification-id", "mensaje": "registrada"}


@pytest.mark.anyio
async def test_notificaciones_retorna_respuesta_de_alerta_ya_activa(
    install_http_handler,
    monkeypatch,
):
    install_http_handler(
        lambda request: httpx.Response(
            200,
            json={
                "id": "notification-id",
                "duplicada": True,
                "mensaje": "Ya existe una alerta activa para esta condición",
            },
        )
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )

    response = await NotificacionesClient().notificar(
        "COND-01",
        "Condición urgente",
    )

    assert response == {
        "id": "notification-id",
        "duplicada": True,
        "mensaje": "Ya existe una alerta activa para esta condición",
    }


@pytest.mark.anyio
async def test_notificaciones_consulta_estado_por_id_con_api_key(
    install_http_handler,
    monkeypatch,
):
    captured = []
    notification_id = "0b6f1c7e-5f4e-4d62-9c1a-3f6d0f2f9a11"
    expected = {
        "id": notification_id,
        "tipo": "STOCK_BAJO_PRODUCTO",
        "datos": {"productoId": "CAD-1", "stockActual": 2, "stockMinimo": 10},
    }
    install_http_handler(
        lambda request: captured.append(request) or httpx.Response(200, json=expected)
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_base_url",
        "https://3-147-227-180.sslip.io/",
    )

    response = await NotificacionesClient().obtener_estado(notification_id)

    request = captured[0]
    assert request.method == "GET"
    assert request.url.path == f"/notificaciones/estado/{notification_id}"
    assert request.headers["X-API-Key"] == "fabricacion-api-key"
    assert response == expected


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("codigo_condicion", "descripcion", "evento"),
    [
        ("bad code", "Condición urgente", "DETECTADA"),
        ("COND-01", " ", "DETECTADA"),
        ("COND-01", "Condición urgente", "INVALIDO"),
    ],
)
async def test_notificaciones_rechaza_datos_que_no_cumplen_hu_not_05(
    install_http_handler,
    monkeypatch,
    codigo_condicion,
    descripcion,
    evento,
):
    requests = []
    install_http_handler(
        lambda request: requests.append(request) or httpx.Response(201, json={})
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )

    with pytest.raises(ValueError):
        await NotificacionesClient().notificar(codigo_condicion, descripcion, evento)

    assert requests == []


@pytest.mark.anyio
async def test_notificaciones_registra_callback_y_guarda_secreto_en_entorno(
    install_http_handler,
    monkeypatch,
):
    captured = []
    secret = "s" * 40
    install_http_handler(
        lambda request: captured.append(request)
        or httpx.Response(
            201,
            json={
                "id": 1,
                "url": "https://fabricacion.example.com/notificaciones/callbacks",
                "secreto": secret,
            },
        )
    )
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )
    monkeypatch.setattr(settings, "notificaciones_callback_secret", SecretStr(""))
    monkeypatch.delenv("NOTIFICACIONES_CALLBACK_SECRET", raising=False)

    response = await NotificacionesClient().registrar_callback(
        "https://fabricacion.example.com/notificaciones/callbacks"
    )

    request = captured[0]
    assert request.method == "PUT"
    assert request.url.path == "/notificaciones/callbacks"
    assert request.headers["X-API-Key"] == "fabricacion-api-key"
    assert json.loads(request.read()) == {
        "url": "https://fabricacion.example.com/notificaciones/callbacks"
    }
    assert settings.notificaciones_callback_secret.get_secret_value() == secret
    assert os.environ["NOTIFICACIONES_CALLBACK_SECRET"] == secret
    assert response is not None
    assert "secreto" not in response


@pytest.mark.anyio
async def test_notificaciones_no_registra_callback_con_url_no_https(install_http_handler):
    requests = []
    install_http_handler(
        lambda request: requests.append(request) or httpx.Response(201, json={})
    )

    with pytest.raises(ValueError, match="HTTPS"):
        await NotificacionesClient().registrar_callback(
            "http://fabricacion.example.com/notificaciones/callbacks"
        )

    assert requests == []


@pytest.mark.anyio
async def test_notificaciones_sin_api_key_falla_sin_enviar_peticion(
    install_http_handler,
    monkeypatch,
):
    requests = []
    install_http_handler(
        lambda request: requests.append(request) or httpx.Response(201, json={})
    )
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr(""))

    with pytest.raises(RuntimeError, match="NOTIFICACIONES_API_KEY"):
        await NotificacionesClient().notificar("COND-01", "Condición urgente")

    assert requests == []


@pytest.mark.anyio
async def test_notificaciones_expone_error_de_conexion(install_http_handler, monkeypatch):
    def handler(request):
        raise httpx.ConnectError("notifications unavailable", request=request)

    install_http_handler(handler)
    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )

    with pytest.raises(httpx.ConnectError):
        await NotificacionesClient().notificar("COND-01", "Condición urgente")


@pytest.mark.anyio
async def test_notificaciones_marca_como_leida(
    install_http_handler,
    monkeypatch,
):
    captured = []
    notification_id = "0b6f1c7e-5f4e-4d62-9c1a-3f6d0f2f9a11"

    expected = {
        "mensaje": "Notificación marcada como leída"
    }

    install_http_handler(
        lambda request: captured.append(request)
        or httpx.Response(200, json=expected)
    )

    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )

    response = await NotificacionesClient().marcar_como_leida(
        notification_id
    )

    request = captured[0]

    assert request.method == "PATCH"
    assert request.url.path == (
        f"/notificaciones/estado/{notification_id}/leida"
    )
    assert request.headers["X-API-Key"] == "fabricacion-api-key"
    assert response == expected


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [401, 403, 404, 500, 503])
async def test_marcar_como_leida_expone_error_http(
    install_http_handler,
    monkeypatch,
    status_code,
):
    install_http_handler(
        lambda request: httpx.Response(status_code)
    )

    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )

    with pytest.raises(httpx.HTTPStatusError) as error:
        await NotificacionesClient().marcar_como_leida(
            "notification-id"
        )

    assert error.value.response.status_code == status_code


@pytest.mark.anyio
async def test_marcar_como_leida_en_modo_mock(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")

    result = await NotificacionesClient().marcar_como_leida(
        "notification-id"
    )

    assert result is None


@pytest.mark.anyio
async def test_marcar_como_leida_rechaza_respuesta_invalida(
    install_http_handler,
    monkeypatch,
):
    install_http_handler(
        lambda request: httpx.Response(200, json=[])
    )

    monkeypatch.setattr(
        settings,
        "notificaciones_api_key",
        SecretStr("fabricacion-api-key"),
    )

    with pytest.raises(TypeError, match="respuesta inválida"):
        await NotificacionesClient().marcar_como_leida(
            "notification-id"
        )