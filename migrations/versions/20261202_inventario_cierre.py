import sqlalchemy as sa
from alembic import op

revision = "20261202_inventario_cierre"
down_revision = "20261201_cierre_fields"
branch_labels = None
depends_on = None


def _columnas() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("fabricaciones"):
        return set()
    return {column["name"] for column in inspector.get_columns("fabricaciones")}


def upgrade() -> None:
    columnas = _columnas()
    if "inventario_ingreso_confirmado" not in columnas:
        op.add_column(
            "fabricaciones",
            sa.Column(
                "inventario_ingreso_confirmado",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )
    if "inventario_salida_pendiente" not in columnas:
        op.add_column(
            "fabricaciones",
            sa.Column("inventario_salida_pendiente", sa.JSON(), nullable=True),
        )


def downgrade() -> None:
    columnas = _columnas()
    if "inventario_salida_pendiente" in columnas:
        op.drop_column("fabricaciones", "inventario_salida_pendiente")
    if "inventario_ingreso_confirmado" in columnas:
        op.drop_column("fabricaciones", "inventario_ingreso_confirmado")
