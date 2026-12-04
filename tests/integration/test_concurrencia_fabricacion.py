"""Concurrency regressions using independent sessions on an isolated PostgreSQL database."""

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.application.schemas.fabricacion_schema import FabricacionUpdate
from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, TipoProducto
from app.domain.validators import DatosOrden
from app.infrastructure.database.connection import Base
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository

FORMULA = {
    "formulaId": "form-001", "estado": "APROBADA", "version": 2,
    "items": [{"codigo": "MP-00001", "descripcion": "Acero", "cantidad": 3, "unidad": "g"}],
}
GERENTE = {"role": "GERENTE_FABRICACION"}


@pytest.fixture
def postgres(monkeypatch):
    url = os.getenv("FABRICACION_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Configure FABRICACION_TEST_POSTGRES_URL para las pruebas PostgreSQL")
    schema = f"test_fabricacion_{uuid4().hex}"
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"})
    monkeypatch.setattr(settings, "external_mode", "mock")
    with engine.begin() as connection:
        assert connection.dialect.name == "postgresql"
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        engine.dispose()


def sembrar(engine, estado):
    with Session(engine) as db:
        return FabricacionRepository(db).save(Fabricacion(
            referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=2,
            estado=estado,
            formula_snapshot=FORMULA if estado == EstadoFabricacion.VALIDADA else None,
        )).id


@pytest.mark.parametrize("operacion", ["validacion", "inicio"])
def test_editar_durante_consulta_externa_invalida_escritura_obsoleta(postgres, operacion):
    estado = EstadoFabricacion.REGISTRADA if operacion == "validacion" else EstadoFabricacion.VALIDADA
    orden_id = sembrar(postgres, estado)

    async def intercalar():
        consultando, continuar = asyncio.Event(), asyncio.Event()

        async def esperar(respuesta):
            consultando.set()
            await asyncio.wait_for(continuar.wait(), timeout=5)
            return respuesta

        with Session(postgres) as db1, Session(postgres) as db2:
            primero = FabricacionService(db1)
            segundo = FabricacionService(db2)
            primero.materiales.obtener_formula = AsyncMock(return_value=FORMULA)
            if operacion == "validacion":
                async def consultar_stock(_):
                    return await esperar({"disponible": 100})
                primero.inventario.consultar_disponibilidad = consultar_stock
                tarea = asyncio.create_task(primero.validar(orden_id))
            else:
                async def consultar_formula(_):
                    return await esperar(FORMULA)
                primero.materiales.obtener_formula = consultar_formula
                tarea = asyncio.create_task(primero.iniciar(orden_id, GERENTE))

            await asyncio.wait_for(consultando.wait(), timeout=5)
            modificado = segundo.modificar(orden_id, FabricacionUpdate(cantidad=7))
            assert modificado.estado == EstadoFabricacion.REGISTRADA
            continuar.set()
            with pytest.raises(DomainError, match="actualizada por otra solicitud") as error:
                await tarea
            assert error.value.status_code == 409

    asyncio.run(intercalar())
    with Session(postgres) as db:
        orden = FabricacionRepository(db).get(orden_id)
        assert orden is not None
        assert orden.cantidad == 7
        assert orden.estado == EstadoFabricacion.REGISTRADA
        assert orden.formula_snapshot is None
        assert orden.started_at is None


def test_inicio_confirmado_rechaza_modificacion_y_cierre_obsoletos(postgres):
    orden_id = sembrar(postgres, EstadoFabricacion.VALIDADA)
    with Session(postgres) as db1, Session(postgres) as db2:
        repo = FabricacionRepository(db1)
        obsoleta = repo.get(orden_id)
        assert obsoleta is not None
        servicio = FabricacionService(db2)
        servicio.materiales.obtener_formula = AsyncMock(return_value=FORMULA)
        iniciada = asyncio.run(servicio.iniciar(orden_id, GERENTE))
        assert iniciada.estado == EstadoFabricacion.EN_PROCESO

        obsoleta.observaciones = "Escritura tardia"
        with pytest.raises(DomainError, match="actualizada por otra solicitud"):
            repo.save(obsoleta)
        with pytest.raises(DomainError, match="cierre fue actualizado por otra solicitud"):
            repo.save_cierre(obsoleta)
        actual = repo.get(orden_id)
        assert actual is not None
        assert actual.estado == EstadoFabricacion.EN_PROCESO
        assert actual.observaciones is None
        assert actual.revision_cierre == iniciada.revision_cierre


def test_hu09_serializa_dos_notificaciones_distintas_para_la_misma_demanda(postgres):
    consulto_primera, permitir_alta = Event(), Event()
    primera, segunda = UUID(int=10), UUID(int=11)

    def registrar(origen):
        with Session(postgres) as db:
            db.execute(text("SET LOCAL lock_timeout = '10s'"))
            servicio = FabricacionService(db)
            servicio._obtener_datos_desde_notificacion = AsyncMock(
                return_value=DatosOrden(TipoProducto.CADENA, "CAD-1", 8, {"paso": "3/8"}),
            )
            servicio._validar_material_y_formula_notificacion = AsyncMock()
            if origen == primera:
                buscar = servicio.repo.buscar_orden_que_cubre_demanda

                def observar(*args):
                    orden = buscar(*args)
                    assert orden is None
                    consulto_primera.set()
                    assert permitir_alta.wait(timeout=10)
                    return orden

                servicio.repo.buscar_orden_que_cubre_demanda = observar
            return asyncio.run(servicio.registrar_desde_notificacion(origen))

    with ThreadPoolExecutor(max_workers=2) as workers:
        alta = workers.submit(registrar, primera)
        assert consulto_primera.wait(timeout=5)
        reintento = workers.submit(registrar, segunda)
        try:
            limite = time.monotonic() + 5
            with postgres.connect() as db:
                while time.monotonic() < limite:
                    espera = db.scalar(text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_locks
                            WHERE locktype = 'advisory' AND NOT granted
                        )
                    """))
                    if espera:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("La segunda solicitud no espero el bloqueo transaccional")
        finally:
            permitir_alta.set()
        orden = alta.result(timeout=10)
        with pytest.raises(DomainError, match="cubre la demanda") as error:
            reintento.result(timeout=10)
        assert error.value.status_code == 409
        assert error.value.extra["ordenId"] == orden.id
        assert error.value.extra["notificacionId"] == str(segunda)

    with Session(postgres) as db:
        assert [entity.id for entity in FabricacionRepository(db).list(0, 20)] == [orden.id]
