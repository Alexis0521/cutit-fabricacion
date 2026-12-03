from datetime import date

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.exceptions import DomainError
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
            entity.cerrar(date(2026, 1, 2), entity.id)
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
