import re
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator


class CondicionUrgenteCreate(BaseModel):
    tipo: Literal["CONDICION_URGENTE"] = "CONDICION_URGENTE"
    evento: Literal["DETECTADA", "REPUESTO", "RESUELTA"] = "DETECTADA"
    codigoCondicion: str = Field(pattern=r"^[A-Za-z0-9-]{1,30}$")
    descripcion: str = Field(min_length=1, max_length=100)

    @field_validator("codigoCondicion")
    @classmethod
    def codigo_tiene_caracter_alfanumerico(cls, value: str) -> str:
        if re.search(r"[A-Za-z0-9]", value) is None:
            raise ValueError("codigoCondicion debe incluir letras o números")
        return value

    @field_validator("descripcion")
    @classmethod
    def descripcion_no_vacia(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("descripcion no puede estar vacía")
        return value


class ItemNotificacionResponse(BaseModel):
    id: UUID
    tipo: str
    destino: str
    mensaje: str
    fechaRegistro: AwareDatetime
    estado: str
    leida: bool = Field(strict=True)
    productoId: str | None = None
    nombre: str | None = None
    stockActual: int | None = Field(default=None, strict=True)
    stockMinimo: int | None = Field(default=None, strict=True)


class AlertaNotificacionResponse(BaseModel):
    activa: bool = Field(strict=True)
    fechaExpiracion: AwareDatetime | None = None
    fechaResolucion: AwareDatetime | None = None
    motivoResolucion: str | None = None


class DetalleNotificacionResponse(ItemNotificacionResponse):
    fechaLectura: AwareDatetime | None = None
    alerta: AlertaNotificacionResponse | None = None


class ListadoNotificacionesResponse(BaseModel):
    items: list[ItemNotificacionResponse]
    pagina: int = Field(strict=True, ge=1)
    tamano: int = Field(strict=True, ge=1, le=100)
    totalPaginas: int = Field(strict=True, ge=0)
    total: int = Field(strict=True, ge=0)
    mensaje: str | None = None


class FiltrosNotificacionesStock(BaseModel):
    leida: Literal["true", "false"] | None = Field(default=None, description="Filtra por estado de lectura", examples=["false"])
    desde: AwareDatetime | None = Field(default=None, description="Inicio inclusivo en UTC", examples=["2026-12-01T00:00:00Z"])
    hasta: AwareDatetime | None = Field(default=None, description="Fin inclusivo en UTC", examples=["2026-12-07T23:59:59Z"])

    @field_validator("desde", "hasta", mode="before")
    @classmethod
    def fecha_iso(cls, valor: Any) -> Any:
        if valor == "":
            return None
        if isinstance(valor, str):
            return datetime.fromisoformat(valor)
        return valor

    @field_validator("desde", "hasta")
    @classmethod
    def fecha_utc(cls, valor: datetime | None) -> datetime | None:
        if valor is not None and valor.utcoffset() != timedelta(0):
            raise ValueError("Las fechas deben estar en UTC")
        return valor

    @field_validator("leida", mode="before")
    @classmethod
    def lectura_opcional(cls, valor: Any) -> Any:
        return None if valor == "" else valor


class NotificacionStock(BaseModel):
    id: UUID
    productoId: str = Field(pattern=r"\S")
    nombre: str = Field(pattern=r"\S")
    stockActual: int = Field(strict=True, ge=0)
    stockMinimo: int = Field(strict=True, ge=0)
    fechaRegistro: AwareDatetime
    leida: bool

    @field_validator("fechaRegistro")
    @classmethod
    def fecha_registro_en_utc(cls, valor: datetime) -> datetime:
        return valor.astimezone(UTC)


class NotificacionesStockListado(BaseModel):
    items: list[NotificacionStock]


class NotificacionCallback(BaseModel):
    model_config = ConfigDict(extra="allow")

    id: UUID
    tipo: Literal["CONDICION_URGENTE", "STOCK_BAJO_PRODUCTO"]
    equipoEmisor: str = Field(min_length=1)
    equipoDestino: Literal["fabricacion"]
    fechaRegistro: datetime = Field(description="Fecha de registro expresada en UTC")
    mensaje: str = Field(min_length=1, max_length=200)
    datos: dict[str, Any] = Field(
        description=(
            "CONDICION_URGENTE requiere codigoCondicion y descripcion. STOCK_BAJO_PRODUCTO requiere "
            "productoId, nombre, stockActual y stockMinimo, y debe provenir de inventario."
        ),
    )

    @field_validator("fechaRegistro")
    @classmethod
    def fecha_registro_utc(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() != timedelta(0):
            raise ValueError("fechaRegistro debe estar en UTC")
        return value

    @model_validator(mode="after")
    def validar_datos_del_tipo(self) -> "NotificacionCallback":
        if self.tipo == "CONDICION_URGENTE":
            codigo = self.datos.get("codigoCondicion")
            descripcion = self.datos.get("descripcion")
            if (
                not isinstance(codigo, str)
                or not re.fullmatch(r"[A-Za-z0-9-]{1,30}", codigo)
                or re.search(r"[A-Za-z0-9]", codigo) is None
                or not isinstance(descripcion, str)
                or not 1 <= len(descripcion) <= 100
                or not descripcion.strip()
            ):
                raise ValueError("Los datos de la condición urgente no son válidos")
        else:
            producto_id = self.datos.get("productoId")
            nombre = self.datos.get("nombre")
            actual = self.datos.get("stockActual")
            minimo = self.datos.get("stockMinimo")
            id_valido = (
                type(producto_id) is int and producto_id >= 0
            ) or (
                isinstance(producto_id, str)
                and re.fullmatch(r"[A-Za-z0-9-]{1,50}", producto_id) is not None
                and re.search(r"[A-Za-z0-9]", producto_id) is not None
            )
            stock_valido = all(
                type(value) is int and 0 <= value <= 1_000_000
                for value in (actual, minimo)
            )
            if (
                self.equipoEmisor != "inventario"
                or not id_valido
                or not isinstance(nombre, str)
                or not 1 <= len(nombre) <= 100
                or not nombre.strip()
                or not stock_valido
            ):
                raise ValueError("Los datos del producto con stock bajo no son válidos")
        return self
