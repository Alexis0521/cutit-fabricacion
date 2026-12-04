"""Store the integration mode evidenced during validation and production."""

import sqlalchemy as sa
from alembic import op

revision = "20261206_modo_produccion"
down_revision = "20261205_alinea_secuencia_ord"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("fabricaciones", sa.Column("modo_produccion", sa.String(4), nullable=True))


def downgrade() -> None:
    op.drop_column("fabricaciones", "modo_produccion")
