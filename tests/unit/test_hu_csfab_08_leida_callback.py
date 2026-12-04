"""HU_CSFAB_08 - Marcar notificaciones como leídas y registrar la URL de callback."""

import json
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.dependencies import get_fabricacion_service
from app.application.services.fabricacion_service import (
    MSG_NOTIFICACION_NO_ENCONTRADA,
    MSG_NOTIFICACIONES_NO_DISPONIBLE,
    MSG_URL_CALLBACK_INVALIDA,
    FabricacionService,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.core.security import current_user
from app.infrastructure.external.notificaciones_client import (
    NOTIFICACION_STOCK_MOCK,
    NotificacionesClient,
)
from app.main import app

URL_CALLBACK = "https://fabricacion.example.com/notificaciones/callbacks"
MSG_403 = "No tiene autorización para realizar esta operación"


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def simular_notificaciones(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "notificaciones_base_url", "https://notificaciones.example/")
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr("clave-fabricacion"))
    cliente_http = httpx.AsyncClient
    peticiones: list[httpx.Request] = []

    def instalar(handler):
        def registrar(request):
            peticiones.append(request)
            return handler(request)

        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda **kwargs: cliente_http(transport=httpx.MockTransport(registrar), **kwargs),
        )
        return peticiones

    return instalar


def servicio_con_cliente(cliente: Mock) -> FabricacionService:
    service = FabricacionService(Mock())
    service.notificaciones = cliente
    return service


# ------------------------------------------------------------------ cliente


@pytest.mark.anyio
async def test_cliente_marca_leida_con_patch_y_api_key(simular_notificaciones):
    notificacion_id = uuid4()
    peticiones = simular_notificaciones(
        lambda _: httpx.Response(200, json={"mensaje": "Notificación marcada como leída"})
    )

    assert await NotificacionesClient().marcar_leida(notificacion_id) is True

    assert len(peticiones) == 1
    assert peticiones[0].method == "PATCH"
    assert peticiones[0].url.path == f"/notificaciones/estado/{notificacion_id}/leida"
    assert peticiones[0].headers["X-API-Key"] == "clave-fabricacion"


@pytest.mark.anyio
async def test_cliente_notificacion_inexistente_devuelve_false(simular_notificaciones):
    simular_notificaciones(
        lambda _: httpx.Response(404, json={"mensaje": "Notificación no encontrada"})
    )
    assert await NotificacionesClient().marcar_leida(uuid4()) is False


@pytest.mark.anyio
@pytest.mark.parametrize(
    "respuesta",
    [
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(404, text="no encontrado"),
        httpx.Response(405, json={"detail": "Method Not Allowed"}),
    ],
)
async def test_cliente_ruta_no_publicada_no_se_confunde_con_inexistente(
    simular_notificaciones, respuesta,
):
    simular_notificaciones(lambda _: respuesta)
    with pytest.raises(httpx.HTTPStatusError):
        await NotificacionesClient().marcar_leida(uuid4())


@pytest.mark.anyio
@pytest.mark.parametrize("estado", [401, 500])
async def test_cliente_propaga_errores_http(simular_notificaciones, estado):
    simular_notificaciones(lambda _: httpx.Response(estado))
    with pytest.raises(httpx.HTTPStatusError):
        await NotificacionesClient().marcar_leida(uuid4())


@pytest.mark.anyio
async def test_cliente_rechaza_estado_inesperado(simular_notificaciones):
    simular_notificaciones(lambda _: httpx.Response(204))
    with pytest.raises(ValueError):
        await NotificacionesClient().marcar_leida(uuid4())


@pytest.mark.anyio
async def test_cliente_sin_api_key_no_envia_peticion(simular_notificaciones, monkeypatch):
    peticiones = simular_notificaciones(lambda _: httpx.Response(200))
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr(""))
    with pytest.raises(RuntimeError, match="NOTIFICACIONES_API_KEY"):
        await NotificacionesClient().marcar_leida(uuid4())
    assert peticiones == []


@pytest.mark.anyio
async def test_cliente_mock_solo_reconoce_la_notificacion_simulada(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")
    cliente = NotificacionesClient()
    assert await cliente.marcar_leida(NOTIFICACION_STOCK_MOCK.id) is True
    assert await cliente.marcar_leida(uuid4()) is False


# ----------------------------------------------------------------- servicio


@pytest.mark.anyio
async def test_servicio_marca_leida():
    cliente = Mock(marcar_leida=AsyncMock(return_value=True))
    notificacion_id = uuid4()
    await servicio_con_cliente(cliente).marcar_notificacion_leida(notificacion_id)
    cliente.marcar_leida.assert_awaited_once_with(notificacion_id)


@pytest.mark.anyio
async def test_servicio_notificacion_inexistente_responde_404():
    cliente = Mock(marcar_leida=AsyncMock(return_value=False))
    with pytest.raises(DomainError) as error:
        await servicio_con_cliente(cliente).marcar_notificacion_leida(uuid4())
    assert (error.value.status_code, error.value.message) == (404, MSG_NOTIFICACION_NO_ENCONTRADA)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fallo",
    [
        httpx.ConnectError("caído"),
        httpx.HTTPStatusError(
            "401", request=httpx.Request("PATCH", "https://n"), response=httpx.Response(401)
        ),
        ValueError("estado inesperado"),
        RuntimeError("sin API Key"),
    ],
)
async def test_servicio_marcar_leida_traduce_fallos_a_503(fallo):
    cliente = Mock(marcar_leida=AsyncMock(side_effect=fallo))
    with pytest.raises(DomainError) as error:
        await servicio_con_cliente(cliente).marcar_notificacion_leida(uuid4())
    assert (error.value.status_code, error.value.message) == (503, MSG_NOTIFICACIONES_NO_DISPONIBLE)


@pytest.mark.anyio
async def test_servicio_registra_callback_con_la_url_indicada():
    cliente = Mock(registrar_callback=AsyncMock(return_value={"url": URL_CALLBACK}))
    url = await servicio_con_cliente(cliente).registrar_callback_notificaciones(URL_CALLBACK)
    assert url == URL_CALLBACK
    cliente.registrar_callback.assert_awaited_once_with(URL_CALLBACK)


@pytest.mark.anyio
async def test_servicio_usa_la_url_configurada_por_defecto(monkeypatch):
    monkeypatch.setattr(settings, "fabricacion_callback_url", URL_CALLBACK)
    cliente = Mock(registrar_callback=AsyncMock(return_value=None))
    assert await servicio_con_cliente(cliente).registrar_callback_notificaciones() == URL_CALLBACK


@pytest.mark.anyio
@pytest.mark.parametrize("url", ["http://fabricacion.example.com/cb", "no-es-url", ""])
async def test_servicio_rechaza_url_no_https(monkeypatch, url):
    monkeypatch.setattr(settings, "fabricacion_callback_url", "")
    cliente = Mock(registrar_callback=AsyncMock())
    with pytest.raises(DomainError) as error:
        await servicio_con_cliente(cliente).registrar_callback_notificaciones(url)
    assert (error.value.status_code, error.value.message) == (422, MSG_URL_CALLBACK_INVALIDA)
    cliente.registrar_callback.assert_not_awaited()


@pytest.mark.anyio
async def test_servicio_callback_sin_configuracion_explica_el_motivo():
    cliente = Mock(registrar_callback=AsyncMock(side_effect=RuntimeError("Configure X")))
    with pytest.raises(DomainError) as error:
        await servicio_con_cliente(cliente).registrar_callback_notificaciones(URL_CALLBACK)
    assert error.value.status_code == 503
    assert error.value.extra == {"motivo": "Configure X"}


@pytest.mark.anyio
async def test_servicio_callback_url_rechazada_por_notificaciones_responde_422():
    fallo = httpx.HTTPStatusError(
        "422", request=httpx.Request("PUT", "https://n"), response=httpx.Response(422)
    )
    cliente = Mock(registrar_callback=AsyncMock(side_effect=fallo))
    with pytest.raises(DomainError) as error:
        await servicio_con_cliente(cliente).registrar_callback_notificaciones(URL_CALLBACK)
    assert (error.value.status_code, error.value.message) == (422, MSG_URL_CALLBACK_INVALIDA)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "fallo",
    [
        httpx.ConnectError("caído"),
        ValueError("secreto inválido"),
        httpx.HTTPStatusError(
            "401", request=httpx.Request("PUT", "https://n"), response=httpx.Response(401)
        ),
    ],
)
async def test_servicio_callback_traduce_fallos_a_503(fallo):
    cliente = Mock(registrar_callback=AsyncMock(side_effect=fallo))
    with pytest.raises(DomainError) as error:
        await servicio_con_cliente(cliente).registrar_callback_notificaciones(URL_CALLBACK)
    assert (error.value.status_code, error.value.message) == (503, MSG_NOTIFICACIONES_NO_DISPONIBLE)


@pytest.mark.anyio
async def test_registro_de_callback_completo_con_notificaciones_simulado(
    simular_notificaciones, monkeypatch,
):
    secreto = "s" * 40
    monkeypatch.setattr(settings, "notificaciones_callback_secret", SecretStr(""))
    monkeypatch.delenv("NOTIFICACIONES_CALLBACK_SECRET", raising=False)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(404)
        return httpx.Response(201, json={"url": URL_CALLBACK, "secreto": secreto})

    peticiones = simular_notificaciones(handler)

    url = await FabricacionService(Mock()).registrar_callback_notificaciones(URL_CALLBACK)

    assert url == URL_CALLBACK
    assert [p.method for p in peticiones] == ["GET", "PUT"]
    assert json.loads(peticiones[1].read()) == {"url": URL_CALLBACK}
    assert settings.notificaciones_callback_secret.get_secret_value() == secreto


# ---------------------------------------------------------------- endpoints


@pytest.fixture
def cliente_api():
    previos = app.dependency_overrides.copy()
    service = Mock(spec=FabricacionService)
    app.dependency_overrides[get_fabricacion_service] = lambda: service
    app.dependency_overrides[current_user] = lambda: {"role": "GERENTE_FABRICACION"}
    yield TestClient(app), service
    app.dependency_overrides.clear()
    app.dependency_overrides.update(previos)


def url_leida(notificacion_id) -> str:
    return f"/fabricaciones/notificaciones/stock-bajo/{notificacion_id}/leida"


def test_endpoint_marca_leida_responde_200(cliente_api):
    client, service = cliente_api
    notificacion_id = uuid4()

    respuesta = client.patch(url_leida(notificacion_id))

    assert respuesta.status_code == 200
    assert respuesta.json() == {
        "mensaje": "Notificación marcada como leída", "id": str(notificacion_id),
    }
    service.marcar_notificacion_leida.assert_awaited_once_with(notificacion_id)


def test_endpoint_marca_leida_id_invalido_responde_422(cliente_api):
    client, service = cliente_api
    respuesta = client.patch(url_leida("no-es-uuid"))
    assert respuesta.status_code == 422
    assert respuesta.json() == {
        "detail": "El identificador de la notificación no tiene un formato válido"
    }
    service.marcar_notificacion_leida.assert_not_awaited()


@pytest.mark.parametrize(
    ("estado", "mensaje"),
    [(404, MSG_NOTIFICACION_NO_ENCONTRADA), (503, MSG_NOTIFICACIONES_NO_DISPONIBLE)],
)
def test_endpoint_marca_leida_propaga_errores(cliente_api, estado, mensaje):
    client, service = cliente_api
    service.marcar_notificacion_leida.side_effect = DomainError(mensaje, estado)
    respuesta = client.patch(url_leida(uuid4()))
    assert (respuesta.status_code, respuesta.json()) == (estado, {"detail": mensaje})


def test_endpoint_marca_leida_error_inesperado_responde_503(cliente_api):
    client, service = cliente_api
    service.marcar_notificacion_leida.side_effect = RuntimeError("boom")
    respuesta = client.patch(url_leida(uuid4()))
    assert (respuesta.status_code, respuesta.json()) == (
        503, {"detail": MSG_NOTIFICACIONES_NO_DISPONIBLE},
    )


def test_endpoint_registra_callback(cliente_api):
    client, service = cliente_api
    service.registrar_callback_notificaciones.return_value = URL_CALLBACK

    respuesta = client.put("/fabricaciones/notificaciones/callback", json={"url": URL_CALLBACK})

    assert respuesta.status_code == 200
    assert respuesta.json() == {"mensaje": "Callback registrado correctamente", "url": URL_CALLBACK}
    service.registrar_callback_notificaciones.assert_awaited_once_with(URL_CALLBACK)


def test_endpoint_registra_callback_sin_body_usa_la_configurada(cliente_api):
    client, service = cliente_api
    service.registrar_callback_notificaciones.return_value = URL_CALLBACK
    respuesta = client.put("/fabricaciones/notificaciones/callback")
    assert respuesta.status_code == 200
    service.registrar_callback_notificaciones.assert_awaited_once_with(None)


@pytest.mark.parametrize(
    ("fallo", "estado", "detalle"),
    [
        (DomainError(MSG_URL_CALLBACK_INVALIDA, 422), 422, MSG_URL_CALLBACK_INVALIDA),
        (DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503), 503, MSG_NOTIFICACIONES_NO_DISPONIBLE),
        (RuntimeError("boom"), 503, MSG_NOTIFICACIONES_NO_DISPONIBLE),
    ],
)
def test_endpoint_callback_propaga_errores(cliente_api, fallo, estado, detalle):
    client, service = cliente_api
    service.registrar_callback_notificaciones.side_effect = fallo
    respuesta = client.put("/fabricaciones/notificaciones/callback", json={"url": URL_CALLBACK})
    assert (respuesta.status_code, respuesta.json()) == (estado, {"detail": detalle})


@pytest.mark.parametrize("rol", ["FABRICANTE", "ENCARGADO_ENSAMBLAJE"])
@pytest.mark.parametrize(
    ("metodo", "ruta"),
    [("PATCH", url_leida(uuid4())), ("PUT", "/fabricaciones/notificaciones/callback")],
)
def test_endpoints_solo_para_gerente_de_fabricacion(cliente_api, rol, metodo, ruta):
    client, service = cliente_api
    app.dependency_overrides[current_user] = lambda: {"role": rol}
    respuesta = client.request(metodo, ruta)
    assert (respuesta.status_code, respuesta.json()) == (403, {"detail": MSG_403})
    service.marcar_notificacion_leida.assert_not_awaited()
    service.registrar_callback_notificaciones.assert_not_awaited()


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer token-falso"}])
@pytest.mark.parametrize(
    ("metodo", "ruta"),
    [("PATCH", url_leida(uuid4())), ("PUT", "/fabricaciones/notificaciones/callback")],
)
def test_endpoints_sin_credenciales_responden_401(cliente_api, headers, metodo, ruta):
    client, _ = cliente_api
    app.dependency_overrides.pop(current_user)
    respuesta = client.request(metodo, ruta, headers=headers)
    assert (respuesta.status_code, respuesta.json()) == (401, {"detail": "Acceso no autorizado"})
