from contextlib import nullcontext
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.core.security import current_user
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, TipoProducto
from app.domain.validators import DatosOrden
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
        return_value={"disponible": 2, "tipo": "PRODUCTO_TERMINADO"}
    )
    instance.repo.save = Mock()
    instance.repo.verificar_notificacion_no_registrada = Mock()
    instance.repo.verificar_notificacion_previa = Mock()
    return instance


@pytest.mark.anyio
@pytest.mark.parametrize("referencias", [{}, {"CAD-1": "PT-00001"},
                                       {"CAD-1": "PT-00001", "CAD-2": "PT-00001"}])
async def test_http_no_deduce_datos_de_planificacion(service, monkeypatch, referencias):
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", referencias)
    service._validar_material_y_formula_notificacion = AsyncMock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)

    assert error.value.status_code == 422
    requeridos = error.value.extra["datosRequeridos"]
    assert requeridos[:3] == ["tipoProducto", "cantidad", "especificaciones"]
    assert ("referenciaProducto" in requeridos) == (len(referencias) != 1)
    service.inventario.consultar_disponibilidad.assert_awaited_once_with("PT-00001")
    if len(referencias) == 1:
        service._validar_material_y_formula_notificacion.assert_awaited_once_with("CAD-1")
    else:
        service._validar_material_y_formula_notificacion.assert_not_awaited()
    service.repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("cambios", "status"), [
    (None, 404), ({"tipo": "CONDICION_URGENTE"}, 422), ({"stockActual": None}, 422),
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
@pytest.mark.parametrize(
    "estado", ["BORRADOR", "EVALUANDO_PATENTE", "RECHAZADA_POR_INFRACCION", "DESCONTINUADA", None],
)
async def test_mock_rechaza_formula_no_aprobada(monkeypatch, estado):
    monkeypatch.setattr(settings, "external_mode", "mock")
    service = FabricacionService(Mock())
    service.materiales.obtener_formula = AsyncMock(return_value={"estado": estado})
    service.repo.save = Mock()
    service.repo.verificar_notificacion_no_registrada = Mock()
    service.repo.verificar_notificacion_previa = Mock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 422
    assert error.value.extra["campo"] == "formula"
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
@pytest.mark.parametrize(
    ("metodo", "campo"),
    [("obtener_material", "referenciaProducto"), ("obtener_formula", "formula")],
)
@pytest.mark.parametrize("indisponible", [False, True])
async def test_mock_conserva_errores_de_materiales(monkeypatch, metodo, campo, indisponible):
    monkeypatch.setattr(settings, "external_mode", "mock")
    service = FabricacionService(Mock())
    service.repo.verificar_notificacion_no_registrada = Mock()
    service.repo.verificar_notificacion_previa = Mock()
    service.repo.save = Mock()
    request = httpx.Request("GET", "http://materiales/consulta")
    fallo = (
        httpx.ConnectError("Servicio no disponible", request=request)
        if indisponible else
        httpx.HTTPStatusError("Recurso ausente", request=request,
                              response=httpx.Response(404, request=request))
    )
    setattr(service.materiales, metodo, AsyncMock(side_effect=fallo))
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == (503 if indisponible else 422)
    if not indisponible:
        assert error.value.extra["campo"] == campo
    service.repo.save.assert_not_called()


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
    service.repo.buscar_orden_que_cubre_demanda = Mock(return_value=Mock(id="ORD-000100"))
    service.repo.save = Mock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 409
    assert error.value.extra["ordenId"] == "ORD-000100"
    service.repo.buscar_orden_que_cubre_demanda.assert_called_once_with("CAD-1", 8)
    service.repo.save.assert_not_called()

@pytest.mark.anyio
@pytest.mark.parametrize("modo", ["http", "mock"])
async def test_formula_aprobada_pero_incompleta_no_permite_registro(service, monkeypatch, modo):
    monkeypatch.setattr(settings, "external_mode", modo)
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", {"CAD-1": "PT-00001"})
    service._consultar_formula = AsyncMock(return_value={"estado": "APROBADA", "items": []})
    service.repo.bloquear_demanda = Mock()
    with pytest.raises(DomainError) as error:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert error.value.status_code == 422
    assert error.value.extra["campo"] == "formula"
    service.repo.bloquear_demanda.assert_not_called()
    service.repo.save.assert_not_called()

@pytest.mark.anyio
async def test_hu09_rechaza_cantidad_fuera_del_rango_antes_de_persistir(service):
    service._obtener_datos_desde_notificacion = AsyncMock(return_value=DatosOrden(
        TipoProducto.CADENA, "CAD-1", 2**31, {"paso": "3/8"},
    ))
    service._validar_material_y_formula_notificacion = AsyncMock()
    with pytest.raises(DomainError) as fallo:
        await service.registrar_desde_notificacion(NOTIFICACION_STOCK_MOCK.id)
    assert fallo.value.status_code == 422
    assert fallo.value.message == "No fue posible obtener los datos de la orden desde la notificación"
    assert fallo.value.extra["campo"] == "cantidad"
    service._validar_material_y_formula_notificacion.assert_not_awaited()
    service.repo.save.assert_not_called()
