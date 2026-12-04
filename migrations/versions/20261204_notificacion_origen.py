"""Persist the notification UUID for duplicate prevention."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_notificacion_origen"
down_revision = "20261204_merge_cierre"
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    columnas = inspector.get_columns("fabricaciones")
    restricciones = inspector.get_unique_constraints("fabricaciones")
    with op.batch_alter_table("fabricaciones") as table:
        if not any(column["name"] == "notificacion_origen_id" for column in columnas):
            table.add_column(sa.Column("notificacion_origen_id", sa.String(36)))
        if not any(
            constraint["column_names"] == ["notificacion_origen_id"]
            and constraint["name"] == "uq_fabricaciones_notificacion_origen"
            for constraint in restricciones
        ):
            table.create_unique_constraint(
                "uq_fabricaciones_notificacion_origen", ["notificacion_origen_id"],
            )


def downgrade() -> None:
    with op.batch_alter_table("fabricaciones") as table:
        table.drop_constraint("uq_fabricaciones_notificacion_origen", type_="unique")
        table.drop_column("notificacion_origen_id")
