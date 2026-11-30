import sqlalchemy as sa
from alembic import op

revision = "20261130_ensure_fabricaciones_table"
down_revision = "20261125_order_specs_sequence"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if inspector.has_table("fabricaciones"):
        return

    op.create_table(
        "fabricaciones",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("referencia_material", sa.String(length=100), nullable=False),
        sa.Column(
            "tipo_producto",
            sa.Enum("CADENA", "CUCHILLA", name="tipoproducto"),
            nullable=False,
        ),
        sa.Column("cantidad", sa.Integer(), nullable=False),
        sa.Column("observaciones", sa.String(length=250), nullable=True),
        sa.Column(
            "estado",
            sa.Enum(
                "REGISTRADA",
                "VALIDADA",
                "EN_PROCESO",
                "CERRADA",
                name="estadofabricacion",
            ),
            nullable=False,
        ),
        sa.Column(
            "sincronizacion",
            sa.Enum(
                "PENDIENTE",
                "SINCRONIZADO",
                "NO_SINCRONIZADO",
                name="estadosincronizacion",
            ),
            nullable=False,
        ),
        sa.Column("formula_version", sa.String(length=100), nullable=True),
        sa.Column("formula_snapshot", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sync_attempts", sa.Integer(), nullable=False),
        sa.Column("fabricante_id", sa.String(length=100), nullable=True),
        sa.Column("especificaciones_tecnicas", sa.Text(), nullable=True),
        sa.Column("insumos_terceros", sa.JSON(), nullable=True),
        sa.Column(
            "especificaciones",
            sa.JSON(),
            nullable=False,
            server_default=sa.text("'{}'"),
        ),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    # This migration may have found a pre-existing table; dropping it is unsafe.
    pass
