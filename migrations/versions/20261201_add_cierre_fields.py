import sqlalchemy as sa
from alembic import op

revision = "20261201_cierre_fields"
down_revision = "20261130_ensure_fabricaciones_table"
branch_labels = None
depends_on = None


def _columnas() -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table("fabricaciones"):
        return set()
    return {column["name"] for column in inspector.get_columns("fabricaciones")}


def upgrade() -> None:
    columnas = _columnas()
    if "cantidad_producida" not in columnas:
        op.add_column(
            "fabricaciones",
            sa.Column("cantidad_producida", sa.Integer(), nullable=True),
        )
    if "fecha_cierre" not in columnas:
        op.add_column(
            "fabricaciones",
            sa.Column("fecha_cierre", sa.Date(), nullable=True),
        )


def downgrade() -> None:
    columnas = _columnas()
    if "fecha_cierre" in columnas:
        op.drop_column("fabricaciones", "fecha_cierre")
    if "cantidad_producida" in columnas:
        op.drop_column("fabricaciones", "cantidad_producida")
