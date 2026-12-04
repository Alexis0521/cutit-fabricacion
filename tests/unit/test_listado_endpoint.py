from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.security import current_user
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, TipoProducto
from app.infrastructure.database.connection import Base, get_db
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository
from app.main import app

REGISTRADA = EstadoFabricacion.REGISTRADA
VALIDADA = EstadoFabricacion.VALIDADA
CADENA = TipoProducto.CADENA
INICIO = datetime(2026, 12, 1, 5, tzinfo=UTC)
LISTADO = "/fabricaciones"
ERROR_INVENTARIO = "El módulo de Inventario no está disponible por el momento"


@pytest.fixture
def listado(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    usuario = {"role": "FABRICANTE", "sub": "otro-fabricante"}
    sesiones = []

    def db_local():
        with Session(engine) as db:
            sesiones.append(db)
            yield db

    def crear(referencia="PT-00001", estado=REGISTRADA, tipo=CADENA, fecha=INICIO):
        with Session(engine) as db:
            return FabricacionRepository(db).save(Fabricacion(
                referencia_material=referencia,
                tipo_producto=tipo,
                cantidad=4,
                estado=estado,
                created_at=fecha,
                fabricante_id="fabricante-asignado",
            )).id

    monkeypatch.setattr(settings, "external_mode", "mock")
    monkeypatch.setattr(settings, "utc_offset_hours", -5)
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", {})
    monkeypatch.setitem(app.dependency_overrides, get_db, db_local)
    monkeypatch.setitem(app.dependency_overrides, current_user, lambda: usuario)
    try:
        yield TestClient(app), crear, usuario, sesiones
    finally:
        engine.dispose()


def test_listado_combina_filtros_y_fechas_inclusivas(listado):
    client, crear, _, _ = listado
    primero = crear(fecha=INICIO)
    ultimo = crear(fecha=INICIO + timedelta(days=1, microseconds=-1))
    crear(fecha=INICIO - timedelta(microseconds=1))
    crear(fecha=INICIO + timedelta(days=1))
    crear(estado=VALIDADA)
    crear(tipo=TipoProducto.CUCHILLA)
    crear(referencia="PT-000010")

    respuesta = client.get(LISTADO, params={
        "estado": "Registrada", "tipoProducto": "Cadena", "referenciaProducto": "PT-00001",
        "fechaDesde": "2026-12-01", "fechaHasta": "2026-12-01",
    })

    assert respuesta.status_code == 200
    datos = respuesta.json()
    assert datos["total"] == 2
    assert [item["id"] for item in datos["items"]] == [ultimo, primero]
    assert datos["items"][1] == {
        "id": primero, "tipoProducto": "Cadena", "referenciaProducto": "PT-00001",
        "cantidad": 4, "estado": "Registrada", "fechaRegistro": "2026-12-01T05:00:00Z",
    }


def test_listado_por_defecto_20_ordenes_y_mismo_total_por_pagina(listado):
    client, crear, _, _ = listado
    ids = [crear(fecha=INICIO + timedelta(seconds=indice)) for indice in range(23)]
    primera = client.get(LISTADO).json()
    segunda = client.get(LISTADO, params={"pagina": 2}).json()
    alias = client.get(LISTADO, params={"page": 2}).json()
    vacia = client.get(LISTADO, params={"pagina": 30}).json()

    assert primera["pagina"] == 1 and primera["tamano"] == 20 and primera["total"] == 23
    assert [item["id"] for item in primera["items"]] == ids[::-1][:20]
    assert segunda == alias and segunda["pagina"] == 2 and segunda["total"] == 23
    assert [item["id"] for item in segunda["items"]] == ids[::-1][20:]
    assert vacia == {"pagina": 30, "tamano": 20, "total": 23, "items": []}
    assert client.get(LISTADO, params={"referenciaProducto": "NO-EXISTE"}).json() == {
        "pagina": 1, "tamano": 20, "total": 0, "items": [],
    }


@pytest.mark.parametrize(("params", "mensaje"), [
    ({"estado": "registrada"}, "El estado no es válido"),
    ({"tipoProducto": "Motosierra"}, "El tipo de producto no es válido"),
    ({"fechaDesde": "2026-12-02", "fechaHasta": "2026-12-01"},
     "La fecha de inicio no puede ser posterior a la fecha de fin"),
    ({"fechaDesde": "2026-02-30"}, "fechaDesde debe ser una fecha válida (AAAA-MM-DD)"),
    ({"fechaHasta": "20261201"}, "fechaHasta debe ser una fecha válida (AAAA-MM-DD)"),
    ({"modo": "manual"}, "El modo no es válido"),
    ({"pagina": 2, "page": 3}, "pagina y page deben indicar la misma página"),
])
def test_listado_rechaza_filtros_invalidos(listado, params, mensaje):
    client, _, _, _ = listado
    respuesta = client.get(LISTADO, params=params)
    assert (respuesta.status_code, respuesta.json()) == (422, {"detail": mensaje})


def test_listado_roles_misma_visibilidad_y_credenciales(listado, monkeypatch):
    client, crear, usuario, _ = listado
    orden_id = crear()
    fabricante = client.get(LISTADO)
    assert fabricante.status_code == 200
    assert fabricante.json()["items"][0]["id"] == orden_id
    usuario["role"] = "GERENTE_FABRICACION"
    assert client.get(LISTADO).json() == fabricante.json()
    usuario["role"] = "ENCARGADO_ENSAMBLAJE"
    respuesta = client.get(LISTADO)
    assert (respuesta.status_code, respuesta.json()) == (
        403, {"detail": "No tiene autorización para realizar esta operación"},
    )
    monkeypatch.delitem(app.dependency_overrides, current_user)
    for headers in ({}, {"Authorization": "Bearer invalido"}):
        respuesta = client.get(LISTADO, headers=headers)
        assert (respuesta.status_code, respuesta.json()) == (401, {"detail": "Acceso no autorizado"})


def simular_inventario(monkeypatch, sesiones, responder):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "inventario_api_key", SecretStr("inventario-pruebas"))
    llamadas = []

    def atender(request):
        assert request.method == "GET"
        assert request.headers["X-API-Key"] == "inventario-pruebas"
        assert request.url.path.startswith("/inventario/articulos/")
        assert not sesiones[-1].in_transaction()
        codigo = request.url.path.rsplit("/", 1)[1]
        llamadas.append(codigo)
        return responder(codigo)

    cliente_real = httpx.AsyncClient
    transporte = httpx.MockTransport(atender)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: cliente_real(transport=transporte, **kwargs))
    return llamadas


def test_urgencia_http_ordena_antes_de_paginar_y_consulta_cada_codigo_una_vez(listado, monkeypatch):
    client, crear, _, sesiones = listado
    alta = [crear("PT-00001", fecha=INICIO + timedelta(seconds=segundo)) for segundo in range(21)]
    baja = crear("CAD-1", estado=VALIDADA, fecha=INICIO - timedelta(days=1))
    empatada = crear("CAD-2", fecha=INICIO)
    crear("IGNORADA-PROCESO", estado=EstadoFabricacion.EN_PROCESO)
    crear("IGNORADA-CERRADA", estado=EstadoFabricacion.CERRADA)
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", {
        "CAD-1": "PT-00002", "CAD-2": "PT-00002",
    })
    llamadas = simular_inventario(monkeypatch, sesiones, lambda codigo: httpx.Response(200, json={
        "codigo": codigo, "tipo": "PRODUCTO_TERMINADO",
        "existencias": {"PT-00001": 3, "PT-00002": 0}[codigo],
    }))

    primera = client.get(LISTADO, params={"modo": "urgencia"}).json()
    assert primera["total"] == 23
    assert [item["id"] for item in primera["items"]] == [empatada, baja, *alta[::-1][:18]]
    assert sorted(llamadas) == ["PT-00001", "PT-00002"]
    llamadas.clear()
    segunda = client.get(LISTADO, params={"modo": "urgencia", "pagina": 2}).json()
    assert [item["id"] for item in segunda["items"]] == alta[::-1][18:]
    assert sorted(llamadas) == ["PT-00001", "PT-00002"]

    llamadas.clear()
    assert client.get(LISTADO, params={"modo": "urgencia", "estado": "Cerrada"}).json() == {
        "items": [], "pagina": 1, "tamano": 20, "total": 0,
    }
    assert llamadas == []


def test_urgencia_mock_admite_filtros_y_desempata_por_fecha(listado):
    client, crear, _, _ = listado
    antiguo = crear("CAD-1")
    reciente = crear("CAD-2", estado=VALIDADA, fecha=INICIO + timedelta(days=1))
    crear("CUC-1", tipo=TipoProducto.CUCHILLA)
    crear("CAD-3", estado=EstadoFabricacion.EN_PROCESO)

    respuesta = client.get(LISTADO, params={"modo": "urgencia", "tipoProducto": "Cadena"})
    assert respuesta.status_code == 200
    assert [item["id"] for item in respuesta.json()["items"]] == [reciente, antiguo]


@pytest.mark.parametrize(("estado_http", "tipo"), [
    (404, None), (503, None), (200, "MATERIA_PRIMA"),
])
def test_urgencia_sin_existencias_verificables_devuelve_503(listado, monkeypatch, estado_http, tipo):
    client, crear, _, sesiones = listado
    crear()
    simular_inventario(monkeypatch, sesiones, lambda codigo: httpx.Response(estado_http, json={
        "codigo": codigo, "tipo": tipo, "existencias": 0,
    }))

    respuesta = client.get(LISTADO, params={"modo": "urgencia"})
    assert (respuesta.status_code, respuesta.json()) == (503, {"detail": ERROR_INVENTARIO})


def test_listado_reporta_error_inesperado(listado, monkeypatch):
    client, _, _, _ = listado

    def fallar(*args):
        raise RuntimeError("Fallo del repositorio")

    monkeypatch.setattr(FabricacionRepository, "listar_resumen", fallar)
    respuesta = client.get(LISTADO)
    assert (respuesta.status_code, respuesta.json()) == (
        500, {"detail": "La operación no pudo completarse, intente nuevamente más tarde"},
    )
