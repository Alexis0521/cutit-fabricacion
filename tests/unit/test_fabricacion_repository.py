from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)
from app.infrastructure.database.connection import Base
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository


def test_repository_persists_fabricacion_update_fields():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)

    try:
        with Session(engine) as session:
            repository = FabricacionRepository(session)
            entity = Fabricacion(
                referencia_material="MAT-1",
                tipo_producto=TipoProducto.CADENA,
                cantidad=3,
                fabricante_id="fab-1",
                especificaciones_tecnicas="Acero inoxidable",
                insumos_terceros=[{"nombre": "Tornillo", "cantidad": 4}],
                estado=EstadoFabricacion.VALIDADA,
            )

            repository.save(entity)
            loaded = repository.get(entity.id)

        assert loaded is not None
        assert loaded.fabricante_id == "fab-1"
        assert loaded.especificaciones_tecnicas == "Acero inoxidable"
        assert loaded.insumos_terceros == [{"nombre": "Tornillo", "cantidad": 4}]
        assert loaded.estado == EstadoFabricacion.VALIDADA
    finally:
        engine.dispose()


def test_repository_persists_cierre_fields():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)

    try:
        with Session(engine) as session:
            repository = FabricacionRepository(session)
            entity = Fabricacion(
                referencia_material="MAT-1",
                tipo_producto=TipoProducto.CADENA,
                cantidad=3,
                estado=EstadoFabricacion.EN_PROCESO,
            )
            entity = repository.save(entity)
            entity.cerrar(3, date(2026, 10, 20))
            entity.marcar_no_sincronizada()
            entity.inventario_ingreso_confirmado = True
            entity.inventario_salida_pendiente = [{"codigo": "MP-00002", "cantidad": 2.5}]
            repository.save(entity)

            loaded = repository.get(entity.id)

        assert loaded is not None
        assert loaded.estado == EstadoFabricacion.CERRADA
        assert loaded.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
        assert loaded.cantidad_producida == 3
        assert loaded.fecha_cierre == date(2026, 10, 20)
        assert loaded.closed_at is not None
        assert loaded.inventario_ingreso_confirmado is True
        assert loaded.inventario_salida_pendiente == [{"codigo": "MP-00002", "cantidad": 2.5}]
    finally:
        engine.dispose()


def test_cierre_y_movimientos_persisten_y_una_revision_obsoleta_no_puede_reenviar():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    try:
        with Session(engine) as session:
            repo = FabricacionRepository(session)
            entity = repo.save(Fabricacion(
                referencia_material="PT-00001", tipo_producto=TipoProducto.CADENA,
                cantidad=3, estado=EstadoFabricacion.EN_PROCESO,
            ))
            obsoleta = repo.get(entity.id)
            assert obsoleta is not None
            entity.cerrar(3, date(2026, 1, 2))
            entity.referencia_fabricacion = entity.id
            entity.ingreso_inventario = {"estado": "confirmado", "codigo": "PT-00001"}
            entity.salida_inventario = {"estado": "incierto", "lineas": []}
            repo.save_cierre(entity)

            with pytest.raises(DomainError) as error:
                repo.save_cierre(obsoleta)
            assert error.value.status_code == 409

        with Session(engine) as session:
            cargada = FabricacionRepository(session).get(entity.id)
            assert cargada is not None
            assert cargada.estado == EstadoFabricacion.CERRADA
            assert cargada.fecha_cierre == date(2026, 1, 2)
            assert cargada.referencia_fabricacion == entity.id
            assert cargada.ingreso_inventario == entity.ingreso_inventario
            assert cargada.salida_inventario == entity.salida_inventario
    finally:
        engine.dispose()


@pytest.fixture
def repository():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)

    try:
        with Session(engine) as session:
            yield FabricacionRepository(session)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    "estado",
    [
        EstadoFabricacion.REGISTRADA,
        EstadoFabricacion.VALIDADA,
        EstadoFabricacion.EN_PROCESO,
    ],
)
def test_cobertura_cuenta_estados_abiertos(repository, estado):
    orden = repository.save(Fabricacion(
        referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=50, estado=estado,
        formula_snapshot={"formulaId": "form-001"},
    ))
    assert repository.cobertura_demanda("CAD-1", "mock") == (50, [orden.id])


def test_cobertura_suma_parciales_y_excluye_cerradas_y_otras_referencias(repository):
    assert repository.cobertura_demanda("CAD-1", "mock") == (0, [])
    primera = repository.save(Fabricacion(
        referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=3,
    ))
    segunda = repository.save(Fabricacion(
        referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=5,
        estado=EstadoFabricacion.EN_PROCESO, formula_snapshot={"formulaId": "form-001"},
    ))
    for referencia, estado in (
        ("CAD-1", EstadoFabricacion.CERRADA), ("CAD-2", EstadoFabricacion.VALIDADA),
    ):
        repository.save(Fabricacion(
            referencia_material=referencia, tipo_producto=TipoProducto.CADENA, cantidad=100, estado=estado,
        ))
    assert repository.cobertura_demanda("CAD-1", "mock") == (8, [segunda.id, primera.id])


@pytest.mark.parametrize(("modo", "tipo", "ensamblaje", "formula_id", "evidencia", "captura", "esperada"), [
    ("mock", TipoProducto.CADENA, True, None, None, None, 0),
    ("http", TipoProducto.CADENA, False, "form-001", "http", {"formulaId": "form-001"}, 0),
    ("http", TipoProducto.CUCHILLA, False, None, "http", {"formulaId": "form-001"}, 0),
    ("http", TipoProducto.CUCHILLA, False, "form-001", "mock", {"formulaId": "form-001"}, 0),
    ("http", TipoProducto.CUCHILLA, False, "form-001", "http", None, 0),
    ("http", TipoProducto.CUCHILLA, False, "form-001", "http", {"formulaId": "form-002"}, 0),
    ("http", TipoProducto.CUCHILLA, False, "form-001", "http", {"formulaId": "form-001"}, 10),
])
def test_cobertura_exige_orden_producible(repository, modo, tipo, ensamblaje, formula_id, evidencia, captura, esperada):
    orden = repository.save(Fabricacion(
        referencia_material="PT-00001", tipo_producto=tipo, cantidad=10,
        estado=EstadoFabricacion.EN_PROCESO, ensamblaje_cadena=ensamblaje,
        formula_id=formula_id, modo_produccion=evidencia, formula_snapshot=captura,
    ))
    assert repository.cobertura_demanda("PT-00001", modo) == (esperada, [orden.id] if esperada else [])
