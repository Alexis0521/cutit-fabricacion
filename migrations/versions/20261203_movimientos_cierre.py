"""Persist manufacturing closure and independent inventory movement outcomes."""

import sqlalchemy as sa
from alembic import op

revision = "20261203_movimientos_cierre"
down_revision = "20261201_add_notification_callbacks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existentes = {columna["name"] for columna in inspector.get_columns("fabricaciones")}
    tiene_referencia_unica = any(
        restriccion["column_names"] == ["referencia_fabricacion"]
        for restriccion in inspector.get_unique_constraints("fabricaciones")
    )
    columnas = (
        sa.Column("fecha_cierre", sa.Date()),
        sa.Column("referencia_fabricacion", sa.String(30)),
        sa.Column("ingreso_inventario", sa.JSON()),
        sa.Column("salida_inventario", sa.JSON()),
        sa.Column("revision_cierre", sa.Integer(), server_default="0", nullable=False),
    )
    with op.batch_alter_table("fabricaciones") as table:
        for columna in columnas:
            if columna.name not in existentes:
                table.add_column(columna)
        if not tiene_referencia_unica:
            table.create_unique_constraint("uq_fabricaciones_referencia", ["referencia_fabricacion"])


def downgrade() -> None:
    with op.batch_alter_table("fabricaciones") as table:
        table.drop_constraint("uq_fabricaciones_referencia", type_="unique")
        table.drop_column("revision_cierre")
        table.drop_column("salida_inventario")
        table.drop_column("ingreso_inventario")
        table.drop_column("referencia_fabricacion")
        table.drop_column("fecha_cierre")
