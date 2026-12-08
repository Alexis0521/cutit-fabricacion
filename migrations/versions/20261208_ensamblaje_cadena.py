"""Distinguish new chain assembly orders from legacy orders."""

import sqlalchemy as sa
from alembic import op

revision = "20261208_ensamblaje_cadena"
down_revision = "20261207_formula_orden"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "fabricaciones", sa.Column("ensamblaje_cadena", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("fabricaciones", "ensamblaje_cadena")
