import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, TipoProducto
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
def test_buscar_orden_que_cubre_demanda(repository, estado):
    entity = Fabricacion(
        referencia_material="CAD-1",
        tipo_producto=TipoProducto.CADENA,
        cantidad=50,
        estado=estado,
    )

    guardada = repository.save(entity)

    resultado = repository.buscar_orden_que_cubre_demanda(
        "CAD-1", 30
    )

    assert resultado is not None
    assert resultado.id == guardada.id
    assert resultado.cantidad == 50


def test_buscar_orden_cubre_demanda_exacta(repository):
    entity = Fabricacion(
        referencia_material="CAD-1",
        tipo_producto=TipoProducto.CADENA,
        cantidad=30,
        estado=EstadoFabricacion.REGISTRADA,
    )

    guardada = repository.save(entity)

    resultado = repository.buscar_orden_que_cubre_demanda(
        "CAD-1", 30
    )

    assert resultado is not None
    assert resultado.id == guardada.id


@pytest.mark.parametrize(
    ("referencia", "cantidad", "estado"),
    [
        ("CAD-1", 20, EstadoFabricacion.REGISTRADA),
        ("CAD-1", 100, EstadoFabricacion.CERRADA),
        ("CAD-2", 100, EstadoFabricacion.EN_PROCESO),
    ],
)
def test_buscar_orden_ignora_ordenes_no_validas(
    repository,
    referencia,
    cantidad,
    estado,
):
    entity = Fabricacion(
        referencia_material=referencia,
        tipo_producto=TipoProducto.CADENA,
        cantidad=cantidad,
        estado=estado,
    )

    repository.save(entity)

    resultado = repository.buscar_orden_que_cubre_demanda(
        "CAD-1", 30
    )

    assert resultado is None


def test_buscar_orden_sin_registros(repository):
    resultado = repository.buscar_orden_que_cubre_demanda(
        "CAD-1", 30
    )

    assert resultado is None


def test_buscar_orden_prioriza_la_mas_antigua(repository):
    primera = repository.save(
        Fabricacion(
            referencia_material="CAD-1",
            tipo_producto=TipoProducto.CADENA,
            cantidad=50,
            estado=EstadoFabricacion.REGISTRADA,
        )
    )

    repository.save(
        Fabricacion(
            referencia_material="CAD-1",
            tipo_producto=TipoProducto.CADENA,
            cantidad=80,
            estado=EstadoFabricacion.VALIDADA,
        )
    )

    resultado = repository.buscar_orden_que_cubre_demanda(
        "CAD-1", 30
    )

    assert resultado is not None
    assert resultado.id == primera.id