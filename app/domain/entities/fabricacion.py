from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from app.core.exceptions import DomainError
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)


@dataclass
class Fabricacion:
    referencia_material: str
    tipo_producto: TipoProducto
    cantidad: int
    observaciones: str | None = None
    fabricante_id: str | None = None
    especificaciones_tecnicas: str | None = None
    id: str = ""
    estado: EstadoFabricacion = EstadoFabricacion.REGISTRADA
    sincronizacion: EstadoSincronizacion = EstadoSincronizacion.PENDIENTE
    formula_version: str | None = None
    formula_snapshot: dict | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    closed_at: datetime | None = None
    sync_attempts: int = 0
    especificaciones: dict[str, Any] = field(default_factory=dict)
    insumos_terceros: list[dict[str, Any]] = field(default_factory=list)

    fecha_cierre: date | None = None
    referencia_fabricacion: str | None = None
    ingreso_inventario: dict | None = None
    salida_inventario: dict | None = None
    revision_cierre: int = 0

    def __post_init__(self) -> None:
        if self.cantidad <= 0:
            raise DomainError("La cantidad debe ser mayor que cero", 422)
        if self.observaciones and len(self.observaciones) > 250:
            raise DomainError("Las observaciones no pueden superar 250 caracteres", 422)

    def validar(self) -> None:
        if self.estado != EstadoFabricacion.REGISTRADA:
            raise DomainError("Solo se pueden validar órdenes Registradas")
        self.estado = EstadoFabricacion.VALIDADA

    def iniciar(self, formula: dict) -> None:
        if self.estado != EstadoFabricacion.VALIDADA:
            raise DomainError("Solo se pueden iniciar órdenes Validadas")
        if not isinstance(formula, dict) or not formula.get("version"):
            raise DomainError("La fórmula está incompleta", 409)
        if formula.get("estado") != "APROBADA":
            raise DomainError("La fórmula ya no está aprobada", 409)
        self.formula_version = str(formula["version"])
        self.formula_snapshot = formula
        self.started_at = datetime.now(UTC)
        self.estado = EstadoFabricacion.EN_PROCESO

    def cerrar(self, fecha: date, referencia: str) -> None:
        if self.estado != EstadoFabricacion.EN_PROCESO:
            raise DomainError("No es posible cerrar la orden en su estado actual", 409)
        self.estado = EstadoFabricacion.CERRADA
        self.closed_at = datetime.now(UTC)
        self.fecha_cierre = fecha
        self.referencia_fabricacion = referencia
        self.sincronizacion = EstadoSincronizacion.NO_SINCRONIZADO
