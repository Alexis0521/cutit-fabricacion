"""Advance the order ID sequence past historical identifiers without renumbering orders."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.engine import Connection

revision = "20261205_alinea_secuencia_ord"
down_revision = "20261204_notificacion_origen"
branch_labels = None
depends_on = None

MAX_CONTADOR = 2**63 - 1


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        _alinear_postgresql(bind)
    elif bind.dialect.name == "sqlite":
        _alinear_sqlite(bind)
    else:
        raise RuntimeError("Motor no compatible con la migracion de la secuencia de fabricacion")


def _alinear_postgresql(bind: Connection) -> None:
    # Los registros reservan primero en fabricaciones_secuencia y luego insertan la orden.
    bind.exec_driver_sql("LOCK TABLE fabricaciones_secuencia IN ACCESS EXCLUSIVE MODE")
    bind.exec_driver_sql("LOCK TABLE fabricaciones IN SHARE ROW EXCLUSIVE MODE")
    secuencia = bind.scalar(sa.text(
        "SELECT pg_get_serial_sequence('fabricaciones_secuencia', 'numero')"
    ))
    if not secuencia:
        raise RuntimeError("No se encontro la secuencia de fabricaciones_secuencia.numero")

    op.alter_column("fabricaciones_secuencia", "numero", type_=sa.BigInteger())
    # ALTER conserva el bloqueo de la secuencia hasta el commit y permite superar INTEGER.
    bind.exec_driver_sql(f"ALTER SEQUENCE {secuencia} AS bigint")
    ultimo, usado = bind.exec_driver_sql(f"SELECT last_value, is_called FROM {secuencia}").one()
    historico = bind.scalar(sa.text("""
        SELECT COALESCE(MAX(CAST(substring(id FROM 5) AS numeric)), 0)
        FROM fabricaciones WHERE id ~ '^ORD-[0-9]{6,}$'
    """))
    reservado = bind.scalar(sa.text("SELECT COALESCE(MAX(numero), 0) FROM fabricaciones_secuencia"))
    siguiente = max(ultimo + int(usado), int(historico) + 1, reservado + 1)
    if siguiente > MAX_CONTADOR:
        raise RuntimeError("El contador ORD no tiene espacio en BIGINT")
    if siguiente > ultimo + int(usado):
        bind.exec_driver_sql(f"ALTER SEQUENCE {secuencia} RESTART WITH {siguiente}")


def _alinear_sqlite(bind: Connection) -> None:
    # INTEGER PRIMARY KEY es el alias de ROWID en SQLite. Solo se reserva el piso.
    bind.exec_driver_sql("""
        INSERT INTO fabricaciones_secuencia (numero)
        SELECT historico FROM (
            SELECT COALESCE(MAX(CAST(substr(id, 5) AS INTEGER)), 0) AS historico
            FROM fabricaciones WHERE substr(id, 1, 4) = 'ORD-' AND length(id) >= 10
                AND substr(id, 5) NOT GLOB '*[^0-9]*'
        ) WHERE historico > (SELECT COALESCE(MAX(numero), 0) FROM fabricaciones_secuencia)
    """)


def downgrade() -> None:
    # Conservar el avance y el tipo ampliado evita reutilizar IDs tras un downgrade.
    pass
