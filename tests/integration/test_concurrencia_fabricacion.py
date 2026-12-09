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

from app.application.schemas.fabricacion_schema import (
    FabricacionCierre,
    FabricacionCreate,
    FabricacionUpdate,
)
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


@pytest.mark.parametrize("operacion", ["validacion", "faltantes", "inicio"])
@pytest.mark.parametrize("cambio", ["cantidad", "especificaciones", "estado", "formula"])
def test_editar_durante_consulta_externa_invalida_escritura_obsoleta(postgres, operacion, cambio):
    estado = EstadoFabricacion.VALIDADA if operacion == "inicio" else EstadoFabricacion.REGISTRADA
    orden_id = sembrar(postgres, estado)

    async def intercalar():
        consultando, continuar = asyncio.Event(), asyncio.Event()

        async def esperar(respuesta):
            assert not db1.in_transaction()
            consultando.set()
            await asyncio.wait_for(continuar.wait(), timeout=5)
            return respuesta

        with Session(postgres) as db1, Session(postgres) as db2:
            primero = FabricacionService(db1)
            segundo = FabricacionService(db2)
            async def obtener_formula(_):
                assert not db1.in_transaction()
                return FORMULA

            primero.materiales.obtener_formula = obtener_formula
            if operacion != "inicio":
                async def consultar_stock(_):
                    return await esperar({"disponible": 0 if operacion == "faltantes" else 100})
                primero.inventario.consultar_disponibilidad = consultar_stock
                tarea = asyncio.create_task(primero.validar(orden_id))
            else:
                async def consultar_formula(_):
                    return await esperar(FORMULA)
                primero.materiales.obtener_formula = consultar_formula
                tarea = asyncio.create_task(primero.iniciar(orden_id, GERENTE))

            await asyncio.wait_for(consultando.wait(), timeout=5)
            try:
                if cambio == "cantidad":
                    modificado = segundo.modificar(orden_id, FabricacionUpdate(cantidad=7))
                elif cambio == "especificaciones":
                    modificado = segundo.modificar(
                        orden_id, FabricacionUpdate(especificaciones={"paso": "3/8"}),
                    )
                else:
                    orden = segundo.repo.get(orden_id)
                    if cambio == "estado":
                        orden.estado = EstadoFabricacion.EN_PROCESO
                    else:
                        orden.formula_snapshot = {**FORMULA, "version": 3}
                    modificado = segundo.repo.save(orden)
            finally:
                continuar.set()
            with pytest.raises(DomainError, match="actualizada por otra solicitud") as error:
                await tarea
            assert error.value.status_code == 409
            assert not db1.in_transaction()
            return modificado

    modificado = asyncio.run(intercalar())
    with Session(postgres) as db:
        orden = FabricacionRepository(db).get(orden_id)
        assert orden == modificado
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


def test_hu09_cobertura_http_exige_captura_compatible_en_postgres(postgres):
    with Session(postgres) as db:
        repo = FabricacionRepository(db)
        for formula_capturada in ("form-incorrecta", "form-001"):
            orden = repo.save(Fabricacion(
                referencia_material="PT-00001", cantidad=5, tipo_producto=TipoProducto.CUCHILLA,
                estado=EstadoFabricacion.EN_PROCESO, modo_produccion="http", formula_id="form-001",
                formula_snapshot={**FORMULA, "formulaId": formula_capturada},
            ))
        assert repo.cobertura_demanda("PT-00001", "http") == (5, [orden.id])


@pytest.mark.parametrize("cobertura_previa", [0, 2])
def test_hu09_serializa_dos_notificaciones_distintas_para_la_misma_demanda(postgres, cobertura_previa):
    consulto_primera, permitir_alta = Event(), Event()
    primera, segunda = UUID(int=10), UUID(int=11)
    previas = [sembrar(postgres, EstadoFabricacion.EN_PROCESO)] if cobertura_previa else []

    def registrar(origen):
        with Session(postgres) as db:
            db.execute(text("SET LOCAL lock_timeout = '10s'"))
            servicio = FabricacionService(db)
            servicio._obtener_demanda_desde_notificacion = AsyncMock(return_value=("PT-00001", 8))
            servicio.marcar_notificacion_leida = AsyncMock()
            # Plan sint?tico de cuchilla producible para probar la serializaci?n de la cobertura.
            servicio._plan_reposicion = lambda _, ref, cantidad: DatosOrden(
                TipoProducto.CUCHILLA, ref, cantidad, {"espesor": "2 mm"},
            )
            if origen == primera:
                buscar = servicio.repo.cobertura_demanda

                def observar(*args):
                    orden = buscar(*args)
                    assert orden == (cobertura_previa, previas)
                    consulto_primera.set()
                    assert permitir_alta.wait(timeout=10)
                    return orden

                servicio.repo.cobertura_demanda = observar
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
        assert orden.cantidad == 8 - cobertura_previa
        with pytest.raises(DomainError, match="cubre la demanda") as error:
            reintento.result(timeout=10)
        assert error.value.status_code == 409
        assert error.value.extra["ordenesId"] == [orden.id, *previas]
        assert error.value.extra["notificacionId"] == str(segunda)

    with Session(postgres) as db:
        assert {entity.id for entity in FabricacionRepository(db).list(0, 20)} == {*previas, orden.id}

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
                prefijo = "FI-" if movimiento == "ingresar" else "FS-"
                referencia = evidencia["intentos"][-1]["referencia"]
                assert referencia.startswith(prefijo) and len(referencia) == 25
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

def test_hu03_libera_conexion_antes_de_consultar_formula(postgres):
    orden_id = sembrar(postgres, EstadoFabricacion.REGISTRADA)
    with Session(postgres) as db:
        servicio = FabricacionService(db)

        async def consultar(_):
            assert not db.in_transaction()
            assert postgres.pool.checkedout() == 0
            return FORMULA

        servicio.materiales.obtener_formula = consultar
        resultado = asyncio.run(servicio.formula(orden_id))
        assert resultado["referenciaProducto"] == "CAD-1"
        assert len(resultado["insumos"]) == 1
        assert not db.in_transaction()


@pytest.mark.parametrize(("primera", "segunda", "cantidad", "rechaza_notificacion"), [
    ("manual", "notificacion", 8, True),
    ("modificacion", "notificacion", 8, True),
    ("modificacion", "notificacion", 1, False),
    ("notificacion", "manual", 8, False),
    ("notificacion", "modificacion", 8, False),
    ("manual", "modificacion", 8, False),
    ("manual", "manual", 8, False),
])
def test_operaciones_comparten_bloqueo_de_demanda(
    postgres, primera, segunda, cantidad, rechaza_notificacion,
):
    orden_id = sembrar(postgres, EstadoFabricacion.REGISTRADA)
    if primera == "modificacion" and cantidad == 1:
        with Session(postgres) as db:
            FabricacionService(db).modificar(orden_id, FabricacionUpdate(cantidad=8))
    guardando, liberar = Event(), Event()
    titular = []

    def operar(operacion, primero):
        with Session(postgres) as db:
            servicio = FabricacionService(db)
            servicio._consultar_formula = AsyncMock(return_value=FORMULA)
            servicio._obtener_demanda_desde_notificacion = AsyncMock(return_value=("PT-00001", 8))
            servicio.marcar_notificacion_leida = AsyncMock()
            if primero:
                guardar = servicio.repo.save

                def detener(orden):
                    titular.append(db.scalar(text("SELECT pg_backend_pid()")))
                    guardando.set()
                    assert liberar.wait(timeout=10)
                    return guardar(orden)

                servicio.repo.save = detener

            if operacion == "manual":
                return asyncio.run(servicio.registrar(FabricacionCreate(
                    tipoProducto="Cuchilla", referenciaProducto="CAD-1", cantidad=cantidad,
                    especificaciones={"espesor": "2 mm"}, formulaId="form-001",
                )))
            if operacion == "notificacion":
                return asyncio.run(servicio.registrar_desde_notificacion(UUID(int=53)))
            return servicio.modificar(orden_id, FabricacionUpdate(cantidad=cantidad))

    with ThreadPoolExecutor(max_workers=2) as workers:
        futuro_primero = workers.submit(operar, primera, True)
        assert guardando.wait(timeout=5)
        futuro_segundo = workers.submit(operar, segunda, False)
        try:
            with postgres.connect() as db:
                limite = time.monotonic() + 5
                while time.monotonic() < limite:
                    espera = db.scalar(text("""
                        SELECT EXISTS (
                            SELECT 1 FROM pg_locks
                            WHERE locktype = 'advisory' AND NOT granted
                              AND :titular = ANY(pg_blocking_pids(pid))
                        )
                    """), {"titular": titular[0]})
                    if espera:
                        break
                    time.sleep(0.02)
                else:
                    pytest.fail("La segunda operacion no espero el bloqueo de la referencia")
        finally:
            liberar.set()

        resultado = futuro_primero.result(timeout=10)
        if rechaza_notificacion:
            with pytest.raises(DomainError, match="cubre la demanda") as error:
                futuro_segundo.result(timeout=10)
            assert error.value.status_code == 409
            assert error.value.extra["ordenId"] == resultado.id
        else:
            assert futuro_segundo.result(timeout=10).id != resultado.id


@pytest.mark.parametrize("cambio", [
    {"version": 3},
    {"estado": "BORRADOR"},
    {"items": [{"codigo": "MP-00001", "descripcion": "Acero", "cantidad": 6, "unidad": "g"}]},
])
def test_hu04_no_valida_si_materiales_cambia_formula_durante_consulta_de_stock(postgres, cambio):
    orden_id = sembrar(postgres, EstadoFabricacion.REGISTRADA)
    with Session(postgres) as db:
        servicio = FabricacionService(db)
        formula = FORMULA

        async def consultar_formula(_):
            assert not db.in_transaction()
            assert postgres.pool.checkedout() == 0
            return formula

        async def consultar_stock(_):
            nonlocal formula
            assert not db.in_transaction()
            assert postgres.pool.checkedout() == 0
            formula = {**FORMULA, **cambio}
            return {"disponible": 100}

        servicio.materiales.obtener_formula = consultar_formula
        servicio.inventario.consultar_disponibilidad = consultar_stock
        with pytest.raises(DomainError, match="requiere volver a validar") as error:
            asyncio.run(servicio.validar(orden_id))
        assert error.value.status_code == 409
        assert not db.in_transaction()
        orden = servicio.repo.get(orden_id)
        assert orden.estado == EstadoFabricacion.REGISTRADA
        assert orden.formula_snapshot is None
