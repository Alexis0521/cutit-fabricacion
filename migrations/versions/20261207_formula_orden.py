"""Persist the explicit formula associated with a manufacturing order."""

import sqlalchemy as sa
from alembic import op

revision = "20261207_formula_orden"
down_revision = "20261206_modo_produccion"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fabricaciones", sa.Column("formula_id", sa.Text(), nullable=True))


def downgrade() -> None:
    op.drop_column("fabricaciones", "formula_id")
