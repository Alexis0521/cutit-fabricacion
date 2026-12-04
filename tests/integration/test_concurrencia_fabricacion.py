"""Concurrency regressions using independent sessions on an isolated PostgreSQL database."""

import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from threading import Event
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.application.schemas.fabricacion_schema import FabricacionCierre, FabricacionUpdate
from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, EstadoSincronizacion, TipoProducto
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
            formula_snapshot=FORMULA if estado in (
                EstadoFabricacion.VALIDADA, EstadoFabricacion.EN_PROCESO,
            ) else None,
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

@pytest.mark.parametrize("movimiento", ["ingresar", "descontar"])
def test_hu02_persiste_reclamo_sin_bloqueos_e_impide_envios_concurrentes(postgres, movimiento):
    orden_id = sembrar(postgres, EstadoFabricacion.EN_PROCESO)
    datos = FabricacionCierre(cantidadProducida=2, fechaCierre=date(2026, 1, 2).isoformat())

    async def intercalar():
        reclamada, continuar = asyncio.Event(), asyncio.Event()

        async def esperar(*_):
            assert not db1.in_transaction()
            reclamada.set()
            await asyncio.wait_for(continuar.wait(), timeout=5)
            return True if movimiento == "ingresar" else ([], [])

        with Session(postgres) as db1, Session(postgres) as db2:
            primero = FabricacionService(db1)
            segundo = FabricacionService(db2)
            setattr(primero.inventario, movimiento, esperar)
            segundo.inventario.ingresar = AsyncMock()
            segundo.inventario.descontar = AsyncMock()
            tarea = asyncio.create_task(primero.cerrar(orden_id, datos))
            await asyncio.wait_for(reclamada.wait(), timeout=5)
            try:
                orden = segundo.repo.get(orden_id)
                assert orden.estado == EstadoFabricacion.CERRADA
                assert orden.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
                evidencia = orden.ingreso_inventario if movimiento == "ingresar" else orden.salida_inventario
                assert evidencia["intentos"][-1]["estado"] == "incierto"
                with pytest.raises(DomainError) as segundo_cierre:
                    await segundo.cerrar(orden_id, datos)
                assert segundo_cierre.value.status_code == 409
                with pytest.raises(DomainError) as reintento:
                    await segundo.sincronizar(orden_id)
                assert reintento.value.status_code == 503
                segundo.inventario.ingresar.assert_not_awaited()
                segundo.inventario.descontar.assert_not_awaited()
                db2.rollback()
            finally:
                continuar.set()
            assert (await tarea).sincronizacion == EstadoSincronizacion.SINCRONIZADO

    asyncio.run(intercalar())
    with Session(postgres) as db:
        orden = FabricacionRepository(db).get(orden_id)
        assert orden.sync_attempts == 1
        assert len(orden.ingreso_inventario["intentos"]) == len(orden.salida_inventario["intentos"]) == 1

def test_hu02_dos_reintentos_compiten_sin_duplicar_movimientos(postgres):
    orden_id = sembrar(postgres, EstadoFabricacion.EN_PROCESO)
    datos = FabricacionCierre(cantidadProducida=2, fechaCierre="2026-01-02")

    async def intercalar():
        preparada, continuar = asyncio.Event(), asyncio.Event()
        with Session(postgres) as db1, Session(postgres) as db2:
            primero = FabricacionService(db1)
            segundo = FabricacionService(db2)
            primero.inventario.consultar_disponibilidad = AsyncMock(
                side_effect=httpx.ConnectError("Inventario desconectado"),
            )
            await primero.cerrar(orden_id, datos)

            async def esperar(_):
                assert not db1.in_transaction()
                preparada.set()
                await asyncio.wait_for(continuar.wait(), timeout=5)
                return {"disponible": 100}

            primero.inventario.consultar_disponibilidad = esperar
            primero.inventario.ingresar = AsyncMock()
            primero.inventario.descontar = AsyncMock()
            segundo.inventario.ingresar = AsyncMock(return_value=True)
            segundo.inventario.descontar = AsyncMock(return_value=([], []))
            tarea = asyncio.create_task(primero.sincronizar(orden_id))
            await asyncio.wait_for(preparada.wait(), timeout=5)
            try:
                assert (await segundo.sincronizar(orden_id)).sincronizacion == EstadoSincronizacion.SINCRONIZADO
            finally:
                continuar.set()
            with pytest.raises(DomainError) as conflicto:
                await tarea
            assert conflicto.value.status_code == 409
            primero.inventario.ingresar.assert_not_awaited()
            primero.inventario.descontar.assert_not_awaited()
            segundo.inventario.ingresar.assert_awaited_once()
            segundo.inventario.descontar.assert_awaited_once()

    asyncio.run(intercalar())
