from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any

from app.core.exceptions import DomainError
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoFormula,
    EstadoSincronizacion,
    TipoProducto,
)
from app.domain.validators import (
    MSG_CANTIDAD_PRODUCIDA_DIFERENTE,
    MSG_ESTADO_CIERRE,
    MSG_ESTADO_INICIO,
    validar_formula_aprobada,
)

MSG_NO_REQUIERE_SINCRONIZACION = "La orden no requiere sincronización"
MSG_ORDEN_NO_CERRADA = "La orden aún no ha sido cerrada"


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
    ensamblaje_cadena: bool = False
    formula_id: str | None = None
    formula_version: str | None = None
    formula_snapshot: dict | None = None
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    started_at: datetime | None = None
    closed_at: datetime | None = None
    sync_attempts: int = 0
    especificaciones: dict[str, Any] = field(default_factory=dict)
    insumos_terceros: list[dict[str, Any]] = field(default_factory=list)
    cantidad_producida: int | None = None
    fecha_cierre: date | None = None
    # Progreso de la sincronización con Inventario (el cierre envía dos operaciones):
    # ingreso del producto terminado, y salida de insumos. `None` = aún sin calcular;
    # lista = líneas que Inventario todavía no confirmó; `[]` = salida confirmada.
    inventario_ingreso_confirmado: bool = False
    inventario_salida_pendiente: list[dict[str, Any]] | None = None

    referencia_fabricacion: str | None = None
    ingreso_inventario: dict | None = None
    salida_inventario: dict | None = None
    revision_cierre: int = 0
    notificacion_origen_id: str | None = None
    modo_produccion: str | None = None

    def __post_init__(self) -> None:
        if self.cantidad <= 0:
            raise DomainError("La cantidad debe ser mayor que cero", 422)
        if self.observaciones and len(self.observaciones) > 250:
            raise DomainError("Las observaciones no pueden superar 250 caracteres", 422)

    def validar(self, formula: dict | None = None) -> None:
        if self.estado != EstadoFabricacion.REGISTRADA:
            raise DomainError("Solo se pueden validar órdenes Registradas")
        self.formula_snapshot = formula
        self.estado = EstadoFabricacion.VALIDADA

    def asegurar_orden_validada(self) -> None:
        if self.estado != EstadoFabricacion.VALIDADA:
            raise DomainError(MSG_ESTADO_INICIO, 409)

    def iniciar(self, formula: dict) -> None:
        self.asegurar_orden_validada()
        self.asegurar_formula_iniciable(formula)
        self.formula_version = str(formula["version"])
        self.formula_snapshot = formula
        self.started_at = datetime.now(UTC)
        self.estado = EstadoFabricacion.EN_PROCESO

    @staticmethod
    def asegurar_formula_iniciable(formula: dict) -> None:
        if formula == {}:
            raise DomainError("No existe una fórmula para esa referencia", 404)
        version = formula.get("version") if isinstance(formula, dict) else None
        if (
            not (type(version) is int or (isinstance(version, str) and version.strip()))
            or formula.get("estado") not in tuple(EstadoFormula)
        ):
            raise DomainError("La fórmula está incompleta", 409)
        validar_formula_aprobada(formula.get("estado"))

    def invalidar_validacion(self) -> None:
        self.formula_snapshot = None
        self.modo_produccion = None
        self.estado = EstadoFabricacion.REGISTRADA

    def asegurar_en_proceso(self) -> None:
        if self.estado != EstadoFabricacion.EN_PROCESO:
            raise DomainError(MSG_ESTADO_CIERRE, 409)

    def cerrar(self, cantidad_producida: int, fecha_cierre: date) -> None:
        """Cierre irreversible: la orden queda Cerrada y pendiente de sincronizar."""
        self.asegurar_en_proceso()
        if cantidad_producida != self.cantidad:
            raise DomainError(MSG_CANTIDAD_PRODUCIDA_DIFERENTE, 422)
        self.cantidad_producida = cantidad_producida
        self.fecha_cierre = fecha_cierre
        self.estado = EstadoFabricacion.CERRADA
        self.sincronizacion = EstadoSincronizacion.PENDIENTE
        self.inventario_ingreso_confirmado = False
        self.inventario_salida_pendiente = None
        self.closed_at = datetime.now(UTC)
        self.sync_attempts += 1

    def preparar_reintento_sincronizacion(self) -> None:
        if self.estado != EstadoFabricacion.CERRADA:
            raise DomainError(MSG_ORDEN_NO_CERRADA, 409)
        if self.sincronizacion == EstadoSincronizacion.SINCRONIZADO:
            raise DomainError(MSG_NO_REQUIERE_SINCRONIZACION, 409)
        self.sync_attempts += 1

    def marcar_sincronizada(self) -> None:
        self.sincronizacion = EstadoSincronizacion.SINCRONIZADO

    def marcar_no_sincronizada(self) -> None:
        # La orden permanece Cerrada (el cierre es irreversible); solo se registra
        # que Inventario no confirmó, conservando cantidad y fecha del cierre.
        self.sincronizacion = EstadoSincronizacion.NO_SINCRONIZADO
