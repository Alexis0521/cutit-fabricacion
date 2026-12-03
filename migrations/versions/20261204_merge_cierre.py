"""Join the published Fabricacion and Inventario histories."""

import sqlalchemy as sa
from alembic import op

revision = "20261204_merge_cierre"
down_revision = ("20261203_movimientos_cierre", "20261202_inventario_cierre")
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Develop stored a reference and date only after enforcing produced == ordered.
    # Preserve any explicitly recorded quantity from the other branch.
    op.execute(sa.text("""
        UPDATE fabricaciones
        SET cantidad_producida = cantidad
        WHERE cantidad_producida IS NULL
          AND estado = 'CERRADA'
          AND referencia_fabricacion IS NOT NULL
          AND fecha_cierre IS NOT NULL
    """))


def downgrade() -> None:
    # A real quantity is indistinguishable from one recovered by the upgrade.
    pass
