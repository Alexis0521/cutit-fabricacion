"""Verify the order counter with Alembic and independent PostgreSQL sessions."""

import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from app.application.schemas.fabricacion_schema import FabricacionCreate
from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.security import current_user
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import TipoProducto
from app.domain.validators import DatosOrden
from app.infrastructure.database.connection import get_db
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository
from app.main import app

ANTERIOR = "20261204_notificacion_origen"
ACTUAL = "20261208_ensamblaje_cadena"
ORIGEN = "12000000-0000-4000-8000-000000000001"
INSERTO_HISTORICO = """
    INSERT INTO fabricaciones (
        id, referencia_material, tipo_producto, cantidad, estado, sincronizacion,
        created_at, sync_attempts, notificacion_origen_id, ingreso_inventario
    ) VALUES (
        :id, 'HIST', 'CADENA', 7, 'CERRADA', 'NO_SINCRONIZADO',
        now(), 2, :origen, '{"estado":"incierto"}'
    )
"""


@pytest.fixture
def migraciones_postgres(monkeypatch):
    url = os.getenv("FABRICACION_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Configure FABRICACION_TEST_POSTGRES_URL para las pruebas PostgreSQL")
    esquema = f"test_secuencia_{uuid4().hex}"
    admin = create_engine(url)
    with admin.begin() as conn:
        conn.exec_driver_sql(f'CREATE SCHEMA "{esquema}"')
    opciones = f"-csearch_path={esquema}"
    engine = create_engine(url, connect_args={"options": opciones})
    monkeypatch.setenv("PGOPTIONS", opciones)
    monkeypatch.setattr(settings, "database_url", url)
    monkeypatch.setattr(settings, "external_mode", "mock")
    try:
        yield engine, Config("alembic.ini")
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.exec_driver_sql(f'DROP SCHEMA "{esquema}" CASCADE')
        admin.dispose()


def test_base_nueva_con_una_cabeza_y_primer_id(migraciones_postgres):
    engine, config = migraciones_postgres
    assert ScriptDirectory.from_config(config).get_heads() == [ACTUAL]
    command.upgrade(config, "head")
    with Session(engine) as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == ACTUAL
        repo = FabricacionRepository(db)
        assert repo.siguiente_id() == "ORD-000001"


def test_hu07_detalle_de_notificacion_historica_tras_actualizar_esquema(migraciones_postgres, monkeypatch):
    engine, config = migraciones_postgres
    command.upgrade(config, "20261206_modo_produccion")
    with engine.begin() as db:
        db.execute(text("""
            INSERT INTO fabricaciones (id, referencia_material, tipo_producto, cantidad, estado,
                sincronizacion, created_at, sync_attempts, notificacion_origen_id, especificaciones)
            VALUES ('ORD-000001', 'CAD-1', 'CADENA', 8, 'REGISTRADA', 'PENDIENTE', now(), 0, :origen,
                '{"paso":"3/8"}')
        """), {"origen": ORIGEN})
    with Session(engine) as db:
        with pytest.raises(ProgrammingError) as error:
            FabricacionService(db).detalle("ORD-000001")
        assert error.value.orig.sqlstate == "42703"

    command.upgrade(config, "head")

    def db_local():
        with Session(engine) as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, db_local)
    monkeypatch.setitem(app.dependency_overrides, current_user, lambda: {"role": "GERENTE_FABRICACION"})
    with Session(engine) as db:
        repo = FabricacionRepository(db)
        historica = repo.get("ORD-000001")
        assert historica.notificacion_origen_id == ORIGEN
        assert historica.ensamblaje_cadena is False
        # El INSERT histórico anterior no usa el generador. Consume ese valor sin guardar otra orden.
        assert repo.siguiente_id() == historica.id
        nueva = repo.save(Fabricacion(
            referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=4, ensamblaje_cadena=True,
        ))

    with TestClient(app) as client:
        for orden_id, cantidad in (("ORD-000001", 8), (nueva.id, 4)):
            respuesta = client.get(f"/fabricaciones/{orden_id}")
            assert respuesta.status_code == 200
            assert respuesta.json()["cantidad"] == cantidad
            assert respuesta.json()["materialesPrevistos"] == []
            assert respuesta.json()["materialesConsumidos"] == []


@pytest.mark.parametrize(("historicos", "valor", "usado", "esperado"), [
    (["ORD-000001"], 1, False, "ORD-000002"),
    (["ORD-000001", "ORD-000137"], 5, True, "ORD-000138"),
    (["ORD-000001", "ORD-000137"], 500, True, "ORD-000501"),
    (["ORD-000001"], 500, False, "ORD-000500"),
    (["ORD-2147483647"], 1, False, "ORD-2147483648"),
])
def test_actualizar_preserva_ordenes_y_nunca_retrocede(
    migraciones_postgres, historicos, valor, usado, esperado,
):
    engine, config = migraciones_postgres
    command.upgrade(config, ANTERIOR)
    with engine.begin() as db:
        for indice, id_orden in enumerate(historicos):
            db.execute(text(INSERTO_HISTORICO), {"id": id_orden, "origen": ORIGEN if indice == 0 else None})
        db.execute(text("""
            SELECT setval(pg_get_serial_sequence('fabricaciones_secuencia', 'numero'), :valor, :usado)
        """), {"valor": valor, "usado": usado})
    command.upgrade(config, "head")
    with Session(engine) as db:
        repo = FabricacionRepository(db)
        for indice, id_orden in enumerate(historicos):
            orden = repo.get(id_orden)
            assert orden.cantidad == 7
            assert orden.notificacion_origen_id == (ORIGEN if indice == 0 else None)
            assert orden.ingreso_inventario == {"estado": "incierto"}
            assert orden.sync_attempts == 2
            assert orden.modo_produccion is None
            assert orden.formula_id is None
            assert orden.ensamblaje_cadena is False
        nueva = repo.save(Fabricacion(referencia_material="CAD-1", tipo_producto=TipoProducto.CADENA, cantidad=1))
        assert nueva.id == esperado


def test_altas_manuales_y_desde_notificacion_comparten_secuencia(migraciones_postgres):
    engine, config = migraciones_postgres
    command.upgrade(config, ANTERIOR)
    with engine.begin() as db:
        db.execute(text(INSERTO_HISTORICO), {"id": "ORD-000900", "origen": ORIGEN})
    command.upgrade(config, "head")
    barrera = Barrier(8)

    def registrar(indice):
        referencia = f"CAD-{indice}"
        with Session(engine) as db:
            servicio = FabricacionService(db)
            servicio._consultar_formula = AsyncMock(return_value={"estado": "APROBADA"})
            servicio._obtener_demanda_desde_notificacion = AsyncMock(return_value=(referencia, 2**31 - 1))
            servicio._plan_reposicion = lambda _, ref, cantidad: DatosOrden(
                TipoProducto.CADENA, ref, cantidad, {"paso": "3/8"},
            )
            servicio.marcar_notificacion_leida = AsyncMock()
            barrera.wait(timeout=10)
            if indice % 2:
                return asyncio.run(servicio.registrar_desde_notificacion(UUID(int=indice))).id
            return asyncio.run(servicio.registrar(FabricacionCreate(
                tipoProducto="Cadena", referenciaProducto=referencia, cantidad=2**31 - 1,
                especificaciones={"paso": "3/8"},
            ))).id

    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(registrar, range(8)))
    assert sorted(ids) == [f"ORD-{numero:06}" for numero in range(901, 909)]
    with Session(engine) as db:
        assert db.scalar(text("SELECT COUNT(*) FROM fabricaciones WHERE cantidad=2147483647")) == 8
        assert db.scalar(text("SELECT COUNT(notificacion_origen_id) FROM fabricaciones")) == 5
        assert FabricacionRepository(db).siguiente_id() == "ORD-000909"
