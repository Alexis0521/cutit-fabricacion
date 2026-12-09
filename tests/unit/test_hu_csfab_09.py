from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.application.schemas.notificacion_schema import AlertaNotificacionResponse
from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.core.security import current_user
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, TipoProducto
from app.infrastructure.database.connection import Base, get_db
from app.infrastructure.external.notificaciones_client import NOTIFICACION_STOCK_MOCK
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository
from app.main import app


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "http")
    instance = FabricacionService(Mock())
    instance.notificaciones.obtener_estado = AsyncMock(return_value=NOTIFICACION_STOCK_MOCK)
    instance.inventario.consultar_disponibilidad = AsyncMock(
        return_value={"disponible": 2, "umbralMinimo": 10, "tipo": "PRODUCTO_TERMINADO"}
    )
    instance.repo.save = Mock()
    instance.repo.bloquear_demanda = Mock(return_value=nullcontext())
    instance.repo.cobertura_demanda = Mock(return_value=(0, []))
    instance.repo.verificar_notificacion_no_registrada = Mock()
    instance.repo.verificar_notificacion_previa = Mock()
    return instance


@pytest.mark.anyio
@pytest.mark.parametrize("referencias", [{}, {"CAD-1": "PT-00001"},
                                       {"CAD-1": "PT-00001", "CAD-2": "PT-00001"}])
async def test_http_no_deduce_datos_de_planificacion(service, monkeypatch, referencias):
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", referencias)
    service.materiales.obtener_formula = AsyncMock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)

    assert error.value.status_code == 422
    requeridos = error.value.extra["datosRequeridos"]
    assert requeridos == ["tipoProducto", "especificaciones"]
    service.inventario.consultar_disponibilidad.assert_awaited_once_with("PT-00001")
    service.materiales.obtener_formula.assert_not_awaited()
    service.repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("cambios", "status"), [
    (None, 404), ({"tipo": "CONDICION_URGENTE"}, 422), ({"productoId": None}, 422), ({"destino": "inventario"}, 404), ({"alerta": None}, 422),
])
async def test_valida_notificacion_antes_de_consultar_inventario(service, cambios, status):
    service.notificaciones.obtener_estado.return_value = (
        NOTIFICACION_STOCK_MOCK.model_copy(update=cambios) if cambios is not None else None
    )
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == status
    service.inventario.consultar_disponibilidad.assert_not_awaited()
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_fallo_del_listado_es_503_y_no_un_uuid_inexistente(service):
    service.notificaciones.obtener_estado.side_effect = httpx.ConnectError("sin conexion")
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 503
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_mock_uuid_desconocido_es_404(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")
    service = FabricacionService(Mock())
    service.repo.verificar_notificacion_no_registrada = Mock()
    service.repo.verificar_notificacion_previa = Mock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(UUID(int=1))
    assert error.value.status_code == 404


def test_swagger_mock_registra_y_una_segunda_llamada_detecta_demanda_cubierta(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)

    def db_local():
        with Session(engine) as session:
            yield session

    from app.infrastructure.external import notificaciones_client

    monkeypatch.setattr(notificaciones_client, "_notificacion_mock", NOTIFICACION_STOCK_MOCK)
    monkeypatch.setitem(app.dependency_overrides, get_db, db_local)
    monkeypatch.setitem(
        app.dependency_overrides, current_user, lambda: {"role": "GERENTE_FABRICACION"},
    )
    payload = {"notificacionId": str(NOTIFICACION_STOCK_MOCK.id)}
    try:
        client = TestClient(app)
        primera = client.post("/fabricaciones/desde-notificacion", json=payload)
        assert primera.status_code == 201
        assert primera.json()["estado"] == "Registrada"
        orden_id = primera.json()["id"]
        assert notificaciones_client._notificacion_mock.leida
        assert notificaciones_client._notificacion_mock.alerta == NOTIFICACION_STOCK_MOCK.alerta
        segunda = client.post("/fabricaciones/desde-notificacion", json=payload)
        assert segunda.status_code == 409
        assert segunda.json()["ordenId"] == orden_id
        assert segunda.json()["puedeMarcarComoAtendida"] is False
        with Session(engine) as session:
            repo = FabricacionRepository(session)
            orden = repo.get(orden_id)
            assert orden is not None
            assert orden.cantidad == 8
            assert orden.referencia_material == "CAD-1"
            assert orden.notificacion_origen_id == str(NOTIFICACION_STOCK_MOCK.id)
            orden.estado = EstadoFabricacion.CERRADA
            repo.save(orden)
            with pytest.raises(DomainError) as duplicado:
                repo.save(Fabricacion(
                    referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=8,
                    notificacion_origen_id=str(NOTIFICACION_STOCK_MOCK.id),
                ))
            assert duplicado.value.status_code == 409
        assert client.post("/fabricaciones/desde-notificacion", json=payload).status_code == 409
    finally:
        engine.dispose()

@pytest.mark.anyio
@pytest.mark.parametrize("status", [401, 404, 500, 503])
async def test_error_http_del_listado_no_equivale_a_notificacion_ausente(service, status):
    request = httpx.Request("GET", "http://notificaciones/notificaciones/estado")
    service.notificaciones.obtener_estado.side_effect = httpx.HTTPStatusError(
        "Fallo del listado", request=request, response=httpx.Response(status, request=request),
    )
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 503
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_mock_no_duplica_demanda_cubierta_por_otra_orden(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")
    service = FabricacionService(Mock())
    service.repo.verificar_notificacion_no_registrada = Mock()
    service.repo.verificar_notificacion_previa = Mock()
    service.repo.bloquear_demanda = Mock(return_value=nullcontext())
    service.repo.cobertura_demanda = Mock(return_value=(8, ["ORD-000100", "ORD-000101"]))
    service.repo.save = Mock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 409
    assert error.value.extra["ordenId"] == "ORD-000100"
    assert error.value.extra["ordenesId"] == ["ORD-000100", "ORD-000101"]
    service.repo.cobertura_demanda.assert_called_once_with("CAD-1", "mock")
    service.repo.save.assert_not_called()

@pytest.mark.anyio
async def test_hu09_rechaza_cantidad_fuera_del_rango_antes_de_persistir(service):
    service._obtener_demanda_desde_notificacion = AsyncMock(return_value=("PT-00001", 2**31))
    service.materiales.obtener_formula = AsyncMock()
    with pytest.raises(DomainError) as fallo:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert fallo.value.status_code == 422
    assert fallo.value.message == "No fue posible obtener los datos de la orden desde la notificación"
    assert fallo.value.extra["campo"] == "cantidad"
    service.materiales.obtener_formula.assert_not_awaited()
    service.repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("estado", ["inactiva", "vencida", "resuelta"])
async def test_hu09_rechaza_alertas_no_vigentes(service, estado):
    ahora = datetime.now(UTC)
    alerta = AlertaNotificacionResponse(
        activa=estado != "inactiva",
        fechaExpiracion=ahora - timedelta(minutes=1) if estado == "vencida" else ahora + timedelta(days=1),
        fechaResolucion=ahora if estado == "resuelta" else None,
    )
    service.notificaciones.obtener_estado.return_value = NOTIFICACION_STOCK_MOCK.model_copy(update={"alerta": alerta})
    with pytest.raises(DomainError, match="activa y vigente") as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 422
    service.inventario.consultar_disponibilidad.assert_not_awaited()
    service.repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("ficha", "status"), [
    ({"disponible": "11", "umbralMinimo": "10"}, 409),
    ({"disponible": "10", "umbralMinimo": "10"}, 409),
    ({"disponible": "2"}, 503),
    ({"disponible": "2", "umbralMinimo": "NaN"}, 503),
    ({"disponible": "2", "umbralMinimo": "-1"}, 503),
])
async def test_hu09_contrasta_stock_actual_y_umbral(service, ficha, status):
    service.inventario.consultar_disponibilidad.return_value = {**ficha, "tipo": "PRODUCTO_TERMINADO"}
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == status
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_hu09_fallo_de_inventario_es_503(service):
    service.inventario.consultar_disponibilidad.side_effect = httpx.ReadTimeout("simulado")
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 503
    service.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_hu09_http_simulado_usa_umbral_de_inventario_y_no_escribe(monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "notificaciones_base_url", "https://notificaciones.example")
    monkeypatch.setattr(settings, "inventario_base_url", "https://inventario.example")
    monkeypatch.setattr(settings, "notificaciones_api_key", SecretStr("notificaciones-simulada"))
    monkeypatch.setattr(settings, "notificaciones_callback_secret", SecretStr(""))
    monkeypatch.setattr(settings, "inventario_api_key", SecretStr("inventario-simulada"))
    peticiones = []

    def responder(request):
        peticiones.append((request.method, request.url.path))
        if request.url.host == "notificaciones.example":
            assert request.headers["X-API-Key"] == "notificaciones-simulada"
            return httpx.Response(200, json=NOTIFICACION_STOCK_MOCK.model_dump(mode="json"))
        assert request.headers["X-API-Key"] == "inventario-simulada"
        return httpx.Response(200, json={
            "codigo": "PT-00001", "tipo": "PRODUCTO_TERMINADO", "unidadMedida": None,
            "existencias": 9.51, "umbralMinimo": 9.50,
        })

    cliente_http = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: cliente_http(transport=httpx.MockTransport(responder), **kwargs),
    )
    servicio = FabricacionService(Mock())
    servicio.repo.verificar_notificacion_previa = Mock()
    servicio.repo.save = Mock()
    with pytest.raises(DomainError, match="ya no requiere") as error:
        await servicio.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 409
    assert peticiones == [
        ("GET", f"/notificaciones/estado/{NOTIFICACION_STOCK_MOCK.id}"),
        ("GET", "/inventario/articulos/PT-00001"),
    ]
    servicio.repo.save.assert_not_called()


@pytest.mark.anyio
async def test_hu09_redondea_resta_cobertura_y_marca_leida_tras_guardar(service, monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "mock")
    aviso = Mock()
    monkeypatch.setattr("app.application.services.fabricacion_service.logger.warning", aviso)
    service.inventario.consultar_reposicion = service.inventario.consultar_disponibilidad
    service.inventario.consultar_reposicion.return_value = {
        "disponible": "2.10", "umbralMinimo": "10.11", "tipo": "PRODUCTO_TERMINADO",
    }
    service.repo.cobertura_demanda.return_value = (4, ["ORD-000100"])
    service.repo.save.side_effect = lambda orden: orden

    async def fallo_lectura(notificacion_id):
        assert notificacion_id == NOTIFICACION_STOCK_MOCK.id
        service.repo.save.assert_called_once()
        raise httpx.ReadTimeout("simulado")

    service.notificaciones.marcar_leida = AsyncMock(side_effect=fallo_lectura)
    orden = await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert orden.cantidad == 5
    assert orden.notificacion_origen_id == str(NOTIFICACION_STOCK_MOCK.id)
    assert "no confirmada" in aviso.call_args.args[0]

    service.repo.verificar_notificacion_previa.side_effect = DomainError("Ya existe una orden", 409)
    with pytest.raises(DomainError) as repetida:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert repetida.value.status_code == 409
    service.repo.save.assert_called_once()
    service.notificaciones.marcar_leida.assert_awaited_once()
