from datetime import UTC, date, datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    Date,
    DateTime,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.orm import Mapped, mapped_column

from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)
from app.infrastructure.database.connection import Base


class FabricacionModel(Base):
    __tablename__ = "fabricaciones"
    __table_args__ = (
        UniqueConstraint("referencia_fabricacion", name="uq_fabricaciones_referencia"),
        UniqueConstraint("notificacion_origen_id", name="uq_fabricaciones_notificacion_origen"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    notificacion_origen_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    referencia_material: Mapped[str] = mapped_column(String(100), nullable=False)
    tipo_producto: Mapped[TipoProducto] = mapped_column(SAEnum(TipoProducto), nullable=False)
    cantidad: Mapped[int] = mapped_column(Integer, nullable=False)
    observaciones: Mapped[str | None] = mapped_column(String(250), nullable=True)
    fabricante_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    especificaciones_tecnicas: Mapped[str | None] = mapped_column(Text, nullable=True)
    insumos_terceros: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSON, nullable=True, default=list
    )
    estado: Mapped[EstadoFabricacion] = mapped_column(SAEnum(EstadoFabricacion), nullable=False)
    sincronizacion: Mapped[EstadoSincronizacion] = mapped_column(SAEnum(EstadoSincronizacion), nullable=False)
    ensamblaje_cadena: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    formula_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    formula_version: Mapped[str | None] = mapped_column(String(100), nullable=True)
    formula_snapshot: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    modo_produccion: Mapped[str | None] = mapped_column(String(4), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=lambda: datetime.now(UTC))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    sync_attempts: Mapped[int] = mapped_column(Integer, default=0)
    cantidad_producida: Mapped[int | None] = mapped_column(Integer, nullable=True)
    fecha_cierre: Mapped[date | None] = mapped_column(Date, nullable=True)
    inventario_ingreso_confirmado: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=false()
    )
    inventario_salida_pendiente: Mapped[list[dict[str, object]] | None] = mapped_column(
        JSON, nullable=True
    )
    especificaciones: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)

    referencia_fabricacion: Mapped[str | None] = mapped_column(String(30))
    ingreso_inventario: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    salida_inventario: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    revision_cierre: Mapped[int] = mapped_column(Integer, default=0, server_default="0")


class SecuenciaOrdenModel(Base):
    """Contador atómico para generar los identificadores ORD-000123."""

    __tablename__ = "fabricaciones_secuencia"

    numero: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer, "sqlite"), primary_key=True, autoincrement=True,
    )


class NotificacionCallbackModel(Base):
    __tablename__ = "notificaciones_callbacks_recibidas"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )
