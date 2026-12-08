from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.core.exceptions import DomainError
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)
from app.domain.validators import (
    MSG_CAMPOS_INMUTABLES,
    MSG_SIN_CAMBIOS,
    MSG_SIN_ESPECIFICACIONES,
    MSG_TIPO_INVALIDO,
    FiltrosOrdenes,
    validar_cantidad,
    validar_especificaciones,
    validar_insumos,
    validar_observaciones,
)


class FabricacionCreate(BaseModel):
    """La validación de registro y sus mensajes pertenecen al dominio."""

    model_config = ConfigDict(
        populate_by_name=True,
        json_schema_extra={
            "required": ["tipoProducto", "referenciaProducto", "cantidad", "especificaciones"],
            "allOf": [{
                "if": {"properties": {"tipoProducto": {"const": "Cuchilla"}}},
                "then": {
                    "required": ["formulaId"],
                    "properties": {"formulaId": {"type": "string", "pattern": r"\S"}},
                },
                "else": {"properties": {"formulaId": {"type": "null"}}},
            }],
            "examples": [
                {
                    "tipoProducto": "Cadena", "referenciaProducto": "<codigo-PT-cadena>",
                    "cantidad": 2, "especificaciones": {"paso": "3/8"},
                },
                {
                    "tipoProducto": "Cuchilla", "referenciaProducto": "<codigo-PT-cuchilla>",
                    "formulaId": "<formulaId-confirmado>",
                    "cantidad": 2, "especificaciones": {"espesor": "2 mm"},
                },
            ],
        },
    )

    tipo_producto: Any = Field(
        default=None, alias="tipoProducto", description="Cadena o Cuchilla", json_schema_extra={"examples": ["Cadena"]}
    )
    referencia_material: Any = Field(
        default=None, alias="referenciaProducto", description="Código de producto terminado en Inventario",
        json_schema_extra={"examples": ["<codigo-PT-confirmado>"], "maxLength": 100}
    )
    cantidad: Any = Field(default=None, description="Cantidad entera positiva de la orden", json_schema_extra={"examples": [20]})
    especificaciones: Any = Field(
        default=None, description="Objeto con al menos un atributo técnico no vacío",
        json_schema_extra={"examples": [{"paso": "3/8", "calibre": "0.050"}]}
    )
    formula_id: str | None = Field(
        default=None, alias="formulaId",
        description="Identificador de fórmula aprobada. Obligatorio para Cuchilla; omitir para Cadena.",
    )
    insumos_terceros: Any = Field(
        default=None,
        alias="insumosTerceros",
        description="Opcional. Motosierra o Kit complementario, con cantidad entera positiva",
        json_schema_extra={"examples": [[{"tipo": "Motosierra", "cantidad": 20}]]},
    )
    observaciones: Any = Field(default=None, description="Texto opcional de hasta 250 caracteres")


class FabricacionRegistrada(BaseModel):
    mensaje: str
    id: str
    estado: EstadoFabricacion


class FabricacionUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    cantidad: int | None = Field(default=None, description="Nueva cantidad solicitada, como entero positivo")
    especificaciones: dict[str, Any] | None = Field(default=None, description="Nuevas especificaciones técnicas")
    especificaciones_tecnicas: str | None = Field(default=None, description="Texto técnico heredado")
    insumos_terceros: list[dict[str, Any]] | None = Field(
        default=None, alias="insumosTerceros",
        description="Nueva lista de insumos declarados. También se admite insumos_terceros como nombre heredado.",
    )
    observaciones: str | None = Field(default=None, description="Nueva observación de la orden")

    _cantidad_positiva = field_validator("cantidad", mode="before")(validar_cantidad)
    _atributos_tecnicos = field_validator("especificaciones", mode="before")(validar_especificaciones)
    _insumos_validos = field_validator("insumos_terceros", mode="before")(validar_insumos)
    _observaciones_validas = field_validator("observaciones", mode="before")(validar_observaciones)

    @model_validator(mode="before")
    @classmethod
    def rechazar_campos_inmutables(cls, datos: Any) -> Any:
        if isinstance(datos, dict) and {"formulaId", "formula_id"}.intersection(datos):
            raise DomainError("La fórmula no se puede modificar", 422)
        inmutables = {
            "id", "tipoProducto", "tipo_producto", "referenciaProducto",
            "referencia_material", "referencia_producto",
        }
        if isinstance(datos, dict) and inmutables.intersection(datos):
            raise DomainError(MSG_CAMPOS_INMUTABLES, 422)
        return datos

    @field_validator("especificaciones_tecnicas", mode="before")
    @classmethod
    def validar_texto_tecnico_heredado(cls, valor: Any) -> str:
        if not isinstance(valor, str) or not valor.strip():
            raise DomainError(MSG_SIN_ESPECIFICACIONES, 422)
        return valor

    @model_validator(mode="after")
    def exigir_algun_cambio(self) -> "FabricacionUpdate":
        if not self.model_fields_set:
            raise DomainError(MSG_SIN_CAMBIOS, 422)
        return self


class FabricacionRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    referencia_material: str = Field(description="Nombre heredado de referenciaProducto en el detalle")
    tipo_producto: TipoProducto = Field(description="Nombre heredado de tipoProducto en el detalle")
    cantidad: int
    observaciones: str | None
    estado: EstadoFabricacion
    sincronizacion: EstadoSincronizacion = Field(description="Nombre heredado de sincronizacionInventario en el detalle")
    formula_version: str | None
    created_at: datetime
    started_at: datetime | None
    closed_at: datetime | None
    sync_attempts: int
    especificaciones: dict[str, Any]
    insumos_terceros: list[dict[str, Any]] = Field(description="Nombre heredado de insumosTerceros en el detalle")


class ConsultaFabricaciones(BaseModel):
    estado: str | None = Field(default=None, description="Registrada, Validada, En Proceso o Cerrada", examples=["Registrada"])
    tipoProducto: str | None = Field(default=None, description="Cadena o Cuchilla", examples=["Cuchilla"])
    referenciaProducto: str | None = Field(default=None, description="Coincidencia exacta", examples=["PT-00002"])
    fechaDesde: str | None = Field(default=None, description="Desde AAAA-MM-DD inclusive en la zona de negocio", examples=["2026-12-01"])
    fechaHasta: str | None = Field(default=None, description="Hasta AAAA-MM-DD inclusive en la zona de negocio", examples=["2026-12-07"])
    modo: str | None = Field(default=None, description="urgencia u orden cronológico por defecto", examples=["urgencia"])
    pagina: int | None = Field(default=None, ge=1, description="Página desde 1; por defecto 1", examples=[1])
    page: int | None = Field(default=None, ge=1, description="Alias heredado que debe coincidir con pagina si se indican ambos")

    @staticmethod
    def _fecha(valor: str | None, campo: str) -> date | None:
        if not valor:
            return None
        try:
            fecha = date.fromisoformat(valor)
            if fecha.isoformat() == valor:
                return fecha
        except ValueError:
            pass
        raise DomainError(f"{campo} debe ser una fecha válida (AAAA-MM-DD)", 422)

    def validar_filtros(self, utc_offset_hours: int) -> tuple[int, FiltrosOrdenes]:
        try:
            estado = EstadoFabricacion(self.estado) if self.estado else None
        except ValueError as exc:
            raise DomainError("El estado no es válido", 422) from exc
        try:
            tipo = TipoProducto(self.tipoProducto) if self.tipoProducto else None
        except ValueError as exc:
            raise DomainError(MSG_TIPO_INVALIDO, 422) from exc
        desde = self._fecha(self.fechaDesde, "fechaDesde")
        hasta = self._fecha(self.fechaHasta, "fechaHasta")
        if desde and hasta and desde > hasta:
            raise DomainError("La fecha de inicio no puede ser posterior a la fecha de fin", 422)
        if self.modo not in (None, "", "urgencia"):
            raise DomainError("El modo no es válido", 422)
        if self.pagina is not None and self.page is not None and self.pagina != self.page:
            raise DomainError("pagina y page deben indicar la misma página", 422)

        zona = timezone(timedelta(hours=utc_offset_hours))
        inicio = (
            datetime.combine(desde, time.min, zona).astimezone(UTC)
            if desde and (desde > date.min or utc_offset_hours <= 0) else None
        )
        fin = (
            datetime.combine(hasta + timedelta(days=1), time.min, zona).astimezone(UTC)
            if hasta and hasta < date.max else None
        )
        return self.pagina or self.page or 1, FiltrosOrdenes(
            estado=estado,
            tipo=tipo,
            referencia=(self.referenciaProducto or "").strip() or None,
            desde=inicio,
            hasta_exclusiva=fin,
            urgencia=self.modo == "urgencia",
        )


class OrdenListado(BaseModel):
    id: str
    tipoProducto: TipoProducto
    referenciaProducto: str
    cantidad: int
    estado: EstadoFabricacion
    fechaRegistro: datetime

    @field_validator("fechaRegistro")
    @classmethod
    def fecha_utc(cls, fecha: datetime) -> datetime:
        return fecha.replace(tzinfo=UTC) if fecha.tzinfo is None else fecha.astimezone(UTC)


class FabricacionesListado(BaseModel):
    items: list[OrdenListado]
    pagina: int
    tamano: int
    total: int


class MaterialDetalle(BaseModel):
    codigoMaterial: str
    descripcion: str | None = None
    cantidad: Decimal
    unidadMedida: str | None = None


class MovimientosDetalle(BaseModel):
    modo: str | None
    estadoIngreso: str | None
    estadoSalida: str | None
    lineasPendientes: list[MaterialDetalle]
    lineasInciertas: list[MaterialDetalle]
    lineasSinEvidencia: list[MaterialDetalle]
    lineasRechazadas: list[str]


class FabricacionDetalle(FabricacionRead, OrdenListado):
    formulaId: str | None = None
    insumosTerceros: list[dict[str, Any]]
    sincronizacionInventario: EstadoSincronizacion
    materialesPrevistos: list[MaterialDetalle]
    materialesConsumidos: list[MaterialDetalle]
    movimientosInventario: MovimientosDetalle


class FabricacionCierre(BaseModel):
    model_config = ConfigDict(
        populate_by_name=True,
        json_schema_extra={"required": ["cantidadProducida", "fechaCierre"]},
    )

    cantidad_producida: Any = Field(default=None, alias="cantidadProducida", description="Entero positivo igual a la cantidad original")
    fecha_cierre: Any = Field(default=None, alias="fechaCierre", description="Fecha AAAA-MM-DD no futura")


class CierreResult(FabricacionRead):
    mensaje: str
    cantidadProducida: int | None = None
    fechaCierre: date | None = None
    fechaRegistro: datetime | None = None


class InicioResult(FabricacionRead):
    mensaje: str


class ModificacionResult(BaseModel):
    mensaje: str
    id: str
    estado: EstadoFabricacion


class Faltante(BaseModel):
    codigoMaterial: str
    requerido: float
    disponible: float
    faltante: float


class ValidacionResult(BaseModel):
    mensaje: str
    id: str
    estado: EstadoFabricacion


class ValidacionError(BaseModel):
    detail: str
    faltantes: list[Faltante] | None = None


class NotificacionFabricacionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    notificacion_id: UUID = Field(alias="notificacionId")

class InsumoFormula(BaseModel):
    codigoMaterial: str
    descripcion: str
    cantidadPorUnidad: int | float
    unidadMedida: str


class FormulaRead(BaseModel):
    referenciaProducto: str
    insumos: list[InsumoFormula]
