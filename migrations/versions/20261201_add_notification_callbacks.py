import sqlalchemy as sa
from alembic import op

revision = "20261201_add_notification_callbacks"
down_revision = "20261130_ensure_fabricaciones_table"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("notificaciones_callbacks_recibidas"):
        return

    op.create_table(
        "notificaciones_callbacks_recibidas",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    if sa.inspect(op.get_bind()).has_table("notificaciones_callbacks_recibidas"):
        op.drop_table("notificaciones_callbacks_recibidas")
