from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.core.security import current_user
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, EstadoSincronizacion, TipoProducto
from app.infrastructure.database.connection import Base, get_db
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository
from app.main import app

FORMULA = {"estado": "APROBADA", "version": "2", "items": [{
    "codigo": "MP-00001", "descripcion": "Acero", "cantidad": 2.5, "unidad": "g",
}]}
TERCEROS = [{"tipo": "Motosierra", "cantidad": 2}, {"tipo": "Kit complementario", "cantidad": 1}]
FECHA = datetime(2026, 12, 1, 15, 30, tzinfo=UTC)


@pytest.fixture
def detalle(monkeypatch):
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    escrituras = []
    usuario = {"role": "FABRICANTE", "sub": "otro-fabricante"}

    @event.listens_for(engine, "before_cursor_execute")
    def observar_escrituras(connection, cursor, statement, parameters, context, executemany):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE"}:
            escrituras.append(statement)

    def db_local():
        with Session(engine) as db:
            yield db

    def guardar(**cambios):
        with Session(engine) as db:
            orden = FabricacionRepository(db).save(Fabricacion(
                referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=4,
                created_at=FECHA, fabricante_id="asignado", especificaciones={"paso": "3/8"},
                insumos_terceros=TERCEROS, **cambios,
            ))
            if orden.estado == EstadoFabricacion.CERRADA:
                repo = FabricacionRepository(db)
                cierre = repo.get(orden.id)
                assert cierre is not None
                cierre.ingreso_inventario = cambios.get("ingreso_inventario")
                cierre.salida_inventario = cambios.get("salida_inventario")
                repo.save_cierre(cierre)
        escrituras.clear()
        return orden.id

    def rechazar_http(*args, **kwargs):
        pytest.fail("El detalle no debe consultar Materiales o Inventario")

    monkeypatch.setattr(httpx, "AsyncClient", rechazar_http)
    monkeypatch.setitem(app.dependency_overrides, get_db, db_local)
    monkeypatch.setitem(app.dependency_overrides, current_user, lambda: usuario)
    try:
        yield TestClient(app), guardar, usuario, escrituras
    finally:
        engine.dispose()


@pytest.mark.parametrize("estado", list(EstadoFabricacion))
@pytest.mark.parametrize("modo", ["mock", "http"])
def test_detalle_devuelve_contrato_y_aliases_sin_inferir_consumo(detalle, monkeypatch, estado, modo):
    client, guardar, _, escrituras = detalle
    monkeypatch.setattr(settings, "external_mode", modo)
    orden_id = guardar(
        estado=estado,
        formula_snapshot=None if estado == EstadoFabricacion.REGISTRADA else FORMULA,
    )

    respuesta = client.get(f"/fabricaciones/{orden_id}")
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert {campo: cuerpo[campo] for campo in (
        "id", "tipoProducto", "referenciaProducto", "cantidad", "estado", "fechaRegistro",
        "especificaciones", "insumosTerceros", "sincronizacionInventario",
    )} == {
        "id": orden_id, "tipoProducto": "Cadena", "referenciaProducto": "CAD-1",
        "cantidad": 4, "estado": estado.value, "fechaRegistro": "2026-12-01T15:30:00Z",
        "especificaciones": {"paso": "3/8"}, "insumosTerceros": TERCEROS,
        "sincronizacionInventario": "Pendiente",
    }
    assert cuerpo["tipo_producto"] == cuerpo["tipoProducto"]
    assert cuerpo["referencia_material"] == cuerpo["referenciaProducto"]
    assert cuerpo["insumos_terceros"] == cuerpo["insumosTerceros"]
    assert cuerpo["sincronizacion"] == cuerpo["sincronizacionInventario"]
    assert cuerpo["materialesPrevistos"] == ([] if estado == EstadoFabricacion.REGISTRADA else [{
        "codigoMaterial": "MP-00001", "descripcion": "Acero", "cantidad": "10.0", "unidadMedida": "g",
    }])
    assert cuerpo["materialesConsumidos"] == []
    assert escrituras == []


@pytest.mark.parametrize("tipo", ["Motosierra", "Kit complementario", ""])
def test_detalle_filtra_solo_terceros(detalle, tipo):
    client, guardar, _, escrituras = detalle
    orden_id = guardar(formula_snapshot=FORMULA)
    respuesta = client.get(f"/fabricaciones/{orden_id}", params={"tipoInsumo": tipo})
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["insumosTerceros"] == [
        insumo for insumo in TERCEROS if not tipo or insumo["tipo"] == tipo
    ]
    assert cuerpo["insumosTerceros"] == cuerpo["insumos_terceros"]
    assert len(cuerpo["materialesPrevistos"]) == 1
    assert escrituras == []


@pytest.mark.parametrize("estado_salida", ["pendiente", "incierto", "confirmado"])
def test_detalle_separa_salida_confirmada_de_la_restante(detalle, estado_salida):
    client, guardar, _, escrituras = detalle
    restantes = [
        {"codigo": f"AT-{numero:05}", "cantidad": "1"} for numero in range(1, 52)
    ] if estado_salida != "confirmado" else []
    orden_id = guardar(
        estado=EstadoFabricacion.CERRADA,
        cantidad_producida=4,
        sincronizacion=(EstadoSincronizacion.SINCRONIZADO if estado_salida == "confirmado"
                        else EstadoSincronizacion.NO_SINCRONIZADO),
        formula_snapshot=FORMULA,
        ingreso_inventario={"estado": "confirmado", "modo": "http"},
        salida_inventario={
            "estado": estado_salida,
            "lineas": restantes,
            "lineasRechazadas": ["Línea 1: sin stock"] if estado_salida == "pendiente" else [],
            "confirmadas": [
                {"codigo": "MP-00001", "cantidad": "7.25"},
                {"codigo": "AT-00100", "cantidad": 2},
            ],
        },
    )

    respuesta = client.get(f"/fabricaciones/{orden_id}")
    assert respuesta.status_code == 200
    cuerpo = respuesta.json()
    assert cuerpo["materialesConsumidos"] == [
        {"codigoMaterial": "MP-00001", "descripcion": "Acero", "cantidad": "7.25", "unidadMedida": "g"},
        {"codigoMaterial": "AT-00100", "descripcion": None, "cantidad": "2", "unidadMedida": None},
    ]
    movimientos = cuerpo["movimientosInventario"]
    assert movimientos["estadoIngreso"] == "confirmado"
    assert movimientos["estadoSalida"] == estado_salida
    assert movimientos["modo"] == "http"
    limite = 50 if estado_salida == "incierto" else 0
    assert [item["codigoMaterial"] for item in movimientos["lineasInciertas"]] == [
        linea["codigo"] for linea in restantes[:limite]
    ]
    assert [item["codigoMaterial"] for item in movimientos["lineasPendientes"]] == [
        linea["codigo"] for linea in restantes[limite:]
    ]
    assert escrituras == []


def test_cierre_historico_sin_detalle_no_infiere_consumos(detalle):
    client, guardar, _, _ = detalle
    orden_id = guardar(
        estado=EstadoFabricacion.CERRADA,
        sincronizacion=EstadoSincronizacion.SINCRONIZADO,
        formula_snapshot={"items": [{"codigo": "MP-00001"}]},
        inventario_salida_pendiente=[{"codigo": "MP-00001", "cantidad": 3}],
    )
    cuerpo = client.get(f"/fabricaciones/{orden_id}").json()
    assert cuerpo["materialesPrevistos"] == cuerpo["materialesConsumidos"] == []
    assert cuerpo["movimientosInventario"]["estadoSalida"] is None
    assert cuerpo["movimientosInventario"]["lineasSinEvidencia"][0]["codigoMaterial"] == "MP-00001"


def test_detalle_misma_visibilidad_y_autenticacion(detalle, monkeypatch):
    client, guardar, usuario, _ = detalle
    url = f"/fabricaciones/{guardar()}"
    fabricante = client.get(url)
    assert fabricante.status_code == 200
    for rol in ("GERENTE_FABRICACION", "ENCARGADO_ENSAMBLAJE"):
        usuario["role"] = rol
        assert client.get(url).json() == fabricante.json()
    usuario["role"] = "VENTAS"
    prohibida = client.get(url)
    assert prohibida.status_code == 403
    assert prohibida.json() == {"detail": "No tiene autorización para realizar esta operación"}
    monkeypatch.delitem(app.dependency_overrides, current_user)
    for headers in ({}, {"Authorization": "Bearer incorrecto"}):
        sin_acceso = client.get(url, headers=headers)
        assert sin_acceso.status_code == 401
        assert sin_acceso.json() == {"detail": "Acceso no autorizado"}


def test_detalle_tipo_invalido_y_error_inesperado(detalle, monkeypatch, caplog):
    client, guardar, _, _ = detalle
    url = f"/fabricaciones/{guardar()}"
    caplog.set_level("ERROR", logger="app.api.routes.fabricaciones")
    monkeypatch.setattr("app.api.routes.fabricaciones.logger.disabled", False)
    invalida = client.get(url, params={"tipoInsumo": "Tornillo"})
    assert invalida.status_code == 422
    assert invalida.json() == {"detail": "El tipo de insumo no es válido"}

    assert not caplog.records

    def fallar(*args):
        try:
            raise ValueError("valor-privado-de-la-consulta")
        except ValueError as exc:
            raise RuntimeError("detalle-interno-privado") from exc
    monkeypatch.setattr(FabricacionRepository, "get", fallar)

    respuesta = client.get(url)
    assert respuesta.status_code == 500
    assert respuesta.json() == {"detail": "La operación no pudo completarse, intente nuevamente más tarde"}
    [aviso] = caplog.records
    assert "Fallo inesperado en HU07 (RuntimeError, causa ValueError)" in aviso.getMessage()
    assert "fallar:" in aviso.getMessage()
    for dato in ("valor-privado-de-la-consulta", "detalle-interno-privado"):
        assert dato not in aviso.getMessage()
        assert dato not in respuesta.text

def test_detalle_uuid_valido_inexistente_devuelve_404(detalle):
    client, _, _, escrituras = detalle
    respuesta = client.get(f"/fabricaciones/{uuid4()}")
    assert respuesta.status_code == 404
    assert respuesta.json() == {"detail": "No se encontró la orden"}
    assert escrituras == []


def test_detalle_conserva_el_modo_de_las_confirmaciones_guardadas(detalle, monkeypatch):
    client, guardar, _, _ = detalle
    monkeypatch.setattr(settings, "external_mode", "http")
    orden_id = guardar(
        estado=EstadoFabricacion.CERRADA,
        ingreso_inventario={"estado": "confirmado", "modo": "mock"},
        salida_inventario={
            "estado": "confirmado", "lineas": [],
            "confirmadas": [{"codigo": "ACERO", "cantidad": "10"}],
        },
    )
    cuerpo = client.get(f"/fabricaciones/{orden_id}").json()
    assert cuerpo["movimientosInventario"]["modo"] == "mock"
    assert cuerpo["materialesConsumidos"][0]["cantidad"] == "10"
