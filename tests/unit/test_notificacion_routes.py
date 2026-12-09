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
    service.listar_notificaciones_stock = AsyncMock(return_value={"items": []})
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


def test_desde_notificacion_sin_credenciales_devuelve_401(api_client, monkeypatch):
    client, service = api_client
    monkeypatch.delitem(app.dependency_overrides, current_user)
    respuesta = client.post("/fabricaciones/desde-notificacion", json={"notificacionId": str(uuid4())})
    assert respuesta.status_code == 401
    assert respuesta.json() == {"detail": "Acceso no autorizado"}
    service.registrar_desde_notificacion.assert_not_awaited()


def test_desde_notificacion_error_inesperado_devuelve_500(api_client):
    client, service = api_client
    service.registrar_desde_notificacion.side_effect = RuntimeError("fallo inesperado")
    respuesta = client.post("/fabricaciones/desde-notificacion", json={"notificacionId": str(uuid4())})
    assert respuesta.status_code == 500
    assert respuesta.json() == {
        "detail": "La operación no pudo completarse, intente nuevamente más tarde",
    }


def test_atencion_manual_no_se_publica_en_openapi(api_client):
    client, _ = api_client
    assert "/fabricaciones/desde-notificacion/{notificacion_id}/atendida" not in (
        client.get("/openapi.json").json()["paths"]
    )


@pytest.fixture
def stock_client(monkeypatch):
    from app.application.services.fabricacion_service import FabricacionService

    service = FabricacionService(Mock())
    monkeypatch.setitem(app.dependency_overrides, get_fabricacion_service, lambda: service)
    monkeypatch.setitem(
        app.dependency_overrides, current_user, lambda: {"role": "GERENTE_FABRICACION"},
    )
    return TestClient(app), service


STOCK_PATH = "/fabricaciones/notificaciones/stock-bajo"


def test_stock_mock_devuelve_contrato_y_combina_filtros(stock_client, monkeypatch):
    from app.core.config import settings

    client, _ = stock_client
    monkeypatch.setattr(settings, "external_mode", "mock")
    fecha = "2026-12-01T15:30:00Z"
    resultado = client.get(STOCK_PATH, params={"leida": "false", "desde": fecha, "hasta": fecha})
    assert resultado.status_code == 200
    assert resultado.json() == {"items": [{
        "id": "123e4567-e89b-42d3-a456-426614174000",
        "productoId": "PT-00001",
        "nombre": "Cadena diamantada",
        "stockActual": 2,
        "stockMinimo": 10,
        "fechaRegistro": fecha,
        "leida": False,
    }]}
    assert client.get(STOCK_PATH).json() == resultado.json()
    for filtros in (
        {"leida": "true"},
        {"desde": "2026-12-01T15:31:00Z"},
        {"hasta": "2026-12-01T15:29:00Z"},
    ):
        respuesta = client.get(STOCK_PATH, params=filtros)
        assert respuesta.status_code == 200
        assert respuesta.json() == {"items": []}


@pytest.mark.parametrize("params", [
    {"leida": "yes"}, {"desde": "2026-12-01"}, {"hasta": "2026-12-01T15:30:00-05:00"},
    {"desde": "2026-12-02T00:00:00Z", "hasta": "2026-12-01T23:59:59Z"},
])
def test_stock_rechaza_filtros_invalidos_antes_de_consultar(stock_client, params):
    client, service = stock_client
    service.notificaciones.listar_bajo_stock = AsyncMock()
    assert client.get(STOCK_PATH, params=params).status_code == 422
    service.notificaciones.listar_bajo_stock.assert_not_awaited()


def test_stock_requiere_credenciales_y_rol_gerente(stock_client, monkeypatch):
    client, service = stock_client
    service.notificaciones.listar_bajo_stock = AsyncMock()
    monkeypatch.delitem(app.dependency_overrides, current_user)
    assert client.get(STOCK_PATH).status_code == 401
    monkeypatch.setitem(app.dependency_overrides, current_user, lambda: {"role": "FABRICANTE"})
    respuesta = client.get(STOCK_PATH)
    assert respuesta.status_code == 403
    assert respuesta.json()["detail"] == "No tiene autorización para realizar esta operación"
    service.notificaciones.listar_bajo_stock.assert_not_awaited()


def test_stock_http_ordena_todas_las_paginas_sin_exponer_otro_destino(stock_client, monkeypatch):
    import httpx
    from pydantic import SecretStr

    from app.core.config import settings
    from app.infrastructure.external.notificaciones_client import NOTIFICACION_STOCK_MOCK

    client, _ = stock_client
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr("clave-de-prueba"))
    monkeypatch.setattr(settings, "notificaciones_base_url", "https://notificaciones.example")
    items = [
        NOTIFICACION_STOCK_MOCK.model_dump(mode="json"),
        NOTIFICACION_STOCK_MOCK.model_copy(update={
            "id": uuid4(), "stockActual": 3, "stockMinimo": 30,
        }).model_dump(mode="json"),
        NOTIFICACION_STOCK_MOCK.model_copy(update={
            "id": uuid4(), "destino": "inventario", "stockActual": 0,
        }).model_dump(mode="json"),
    ]
    paginas = []

    def responder(req):
        assert req.method == "GET"
        assert req.url.path == "/notificaciones/estado"
        assert req.headers["X-API-Key"] == "clave-de-prueba"
        params = req.url.params
        assert params["tipo"] == "STOCK_BAJO_PRODUCTO"
        assert params["leida"] == "false"
        assert params["desde"] == "2026-12-01T00:00:00+00:00"
        assert params["hasta"] == "2026-12-02T00:00:00+00:00"
        pagina = int(params["pagina"])
        paginas.append(pagina)
        return httpx.Response(200, json={
            "items": items[:1] if pagina == 1 else items,
            "pagina": pagina,
            "tamano": 100,
            "total": 3,
            "totalPaginas": 2,
        })

    cliente_http = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: cliente_http(transport=httpx.MockTransport(responder), **kwargs),
    )
    resultado = client.get(STOCK_PATH, params={
        "leida": "false", "desde": "2026-12-01T00:00:00Z", "hasta": "2026-12-02T00:00:00Z",
    })
    assert resultado.status_code == 200
    assert paginas == [1, 2]
    assert [item["id"] for item in resultado.json()["items"]] == [items[1]["id"], items[0]["id"]]


@pytest.mark.parametrize("fallo", [401, 500, "incompleta", "minimo_cero"])
def test_stock_reporta_fallo_externo_o_datos_sin_urgencia(stock_client, fallo):
    import httpx

    from app.infrastructure.external.notificaciones_client import NOTIFICACION_STOCK_MOCK

    client, service = stock_client
    if isinstance(fallo, int):
        request = httpx.Request("GET", "https://notificaciones.example/notificaciones/estado")
        service.notificaciones.listar_bajo_stock = AsyncMock(side_effect=httpx.HTTPStatusError(
            "Error de Notificaciones", request=request, response=httpx.Response(fallo),
        ))
    else:
        cambio = {"stockMinimo": 0} if fallo == "minimo_cero" else {"nombre": None}
        service.notificaciones.listar_bajo_stock = AsyncMock(return_value=[
            NOTIFICACION_STOCK_MOCK.model_copy(update=cambio),
        ])

    respuesta = client.get(STOCK_PATH)
    assert respuesta.status_code == 503
    assert respuesta.json()["detail"] == "El módulo de Notificaciones no está disponible por el momento"
    if fallo == "minimo_cero":
        assert respuesta.json()["motivo"] == "El stock mínimo es cero"


@pytest.mark.parametrize("params", [{}, {"leida": "false"}])
def test_hu08_entrega_al_servicio_los_filtros_de_la_ruta(api_client, params):
    client, service = api_client
    respuesta = client.get(STOCK_PATH, params=params)
    assert respuesta.status_code == 200
    assert respuesta.json() == {"items": []}
    filtros = service.listar_notificaciones_stock.await_args.args[0]
    assert filtros.model_dump() == {"leida": params.get("leida"), "desde": None, "hasta": None}


@pytest.mark.parametrize("campo", ["desde", "hasta"])
def test_hu08_rechaza_fechas_malformadas_antes_del_servicio(api_client, campo):
    client, service = api_client
    assert client.get(STOCK_PATH, params={campo: "fecha-invalida"}).status_code == 422
    service.listar_notificaciones_stock.assert_not_awaited()


def test_hu08_publica_solo_el_patch_de_fabricacion(api_client):
    client, _ = api_client
    paths = client.get("/openapi.json").json()["paths"]
    assert STOCK_PATH in paths
    assert "/notificaciones/estado" not in paths
    operacion = paths["/fabricaciones/notificaciones/{id}/leida"]["patch"]
    assert "requestBody" not in operacion
    assert {"204", "401", "403", "404", "422", "503"} == operacion["responses"].keys()
    assert client.patch(f"/notificaciones/estado/{uuid4()}/leida").status_code == 404


@pytest.mark.parametrize(("id_valido", "rol", "status"), [
    (True, "GERENTE_FABRICACION", 204),
    (False, "GERENTE_FABRICACION", 422),
    (True, "FABRICANTE", 403),
    (True, "ENCARGADO_ENSAMBLAJE", 403),
    (True, None, 401),
])
def test_marcar_leida_autorizacion_y_uuid(api_client, monkeypatch, id_valido, rol, status):
    client, service = api_client
    id_notificacion = uuid4()
    if rol is None:
        monkeypatch.delitem(app.dependency_overrides, current_user)
    else:
        monkeypatch.setitem(app.dependency_overrides, current_user, lambda: {"role": rol})
    respuesta = client.patch(f"/fabricaciones/notificaciones/{id_notificacion if id_valido else 'invalido'}/leida")
    assert respuesta.status_code == status
    if status == 204:
        assert respuesta.content == b""
        service.marcar_notificacion_leida.assert_awaited_once_with(id_notificacion)
    else:
        service.marcar_notificacion_leida.assert_not_awaited()


def test_leer_en_mock_actualiza_filtros_sin_resolver_alerta(stock_client, monkeypatch):
    from app.core.config import settings
    from app.infrastructure.external import notificaciones_client

    client, _ = stock_client
    inicial = notificaciones_client.NOTIFICACION_STOCK_MOCK
    monkeypatch.setattr(settings, "external_mode", "mock")
    monkeypatch.setattr(notificaciones_client, "_notificacion_mock", inicial)
    ruta = f"/fabricaciones/notificaciones/{inicial.id}/leida"
    assert client.patch(f"/fabricaciones/notificaciones/{uuid4()}/leida").status_code == 404
    assert client.patch(ruta).status_code == 204
    leida = notificaciones_client._notificacion_mock
    assert leida.fechaLectura is not None
    assert leida.alerta == inicial.alerta
    assert leida.estado == inicial.estado
    assert client.patch(ruta).status_code == 204
    assert notificaciones_client._notificacion_mock == leida
    assert client.get(STOCK_PATH, params={"leida": "false"}).json() == {"items": []}
    assert client.get(STOCK_PATH, params={"leida": "true"}).json()["items"][0]["leida"] is True


@pytest.mark.parametrize(("escenario", "status", "metodos"), [
    ("exito_204", 204, ["GET", "PATCH", "GET"]),
    ("exito_200", 204, ["GET", "PATCH", "GET"]),
    ("ya_leida", 204, ["GET"]),
    ("ausente", 404, ["GET"]),
    ("otro_destino", 404, ["GET"]),
    ("desaparece", 404, ["GET", "PATCH"]),
    ("fallo", 503, ["GET", "PATCH"]),
    ("timeout", 503, ["GET", "PATCH"]),
    ("inesperado", 503, ["GET", "PATCH"]),
    ("no_confirmada", 503, ["GET", "PATCH", "GET"]),
    ("detalle_invalido", 503, ["GET"]),
])
def test_leer_http_simulado(stock_client, monkeypatch, escenario, status, metodos):
    import httpx
    from pydantic import SecretStr

    from app.core.config import settings
    from app.infrastructure.external.notificaciones_client import NOTIFICACION_STOCK_MOCK

    client, _ = stock_client
    item = NOTIFICACION_STOCK_MOCK
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "notificaciones_base_url", "https://notificaciones.example/")
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr("clave-simulada"))
    monkeypatch.setattr(settings, "notificaciones_callback_secret", SecretStr(""))
    peticiones = []

    def responder(request):
        peticiones.append(request.method)
        assert request.headers["X-API-Key"] == "clave-simulada"
        assert request.extensions["timeout"]["read"] == settings.external_timeout_seconds
        if request.method == "PATCH":
            assert request.url.path == f"/notificaciones/estado/{item.id}/leida"
            assert request.content == b""
            if escenario == "timeout":
                raise httpx.ReadTimeout("timeout simulado", request=request)
            return httpx.Response({
                "desaparece": 404, "fallo": 500, "inesperado": 202, "exito_200": 200,
            }.get(escenario, 204))
        assert request.url.path == f"/notificaciones/estado/{item.id}"
        if escenario == "ausente":
            return httpx.Response(404)
        if escenario == "detalle_invalido":
            return httpx.Response(200, json={"leida": True})
        payload = item.model_dump(mode="json")
        if escenario == "otro_destino":
            payload["destino"] = "inventario"
        if escenario == "ya_leida" or (len(peticiones) == 3 and escenario.startswith("exito")):
            payload.update(leida=True, fechaLectura="2026-12-07T12:00:00Z")
        return httpx.Response(200, json=payload)

    cliente_http = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: cliente_http(transport=httpx.MockTransport(responder), **kwargs),
    )
    respuesta = client.patch(f"/fabricaciones/notificaciones/{item.id}/leida")
    assert respuesta.status_code == status
    assert peticiones == metodos
