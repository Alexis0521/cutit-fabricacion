import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from app.core.exceptions import DomainError
from app.domain.enums.estados import EstadoFabricacion, EstadoFormula, TipoProducto

MAX_OBSERVACIONES = 250
MAX_CANTIDAD_ORDEN = 2**31 - 1  # PostgreSQL INTEGER

MSG_DATOS_OBLIGATORIOS = "Faltan datos obligatorios"
MSG_TIPO_INVALIDO = "El tipo de producto no es válido"
MSG_REFERENCIA_INVALIDA = "La referencia de producto no es válida"
MSG_CANTIDAD_INVALIDA = "La cantidad debe ser un número entero mayor que cero"
MSG_SIN_ESPECIFICACIONES = "Faltan las especificaciones técnicas"
MSG_OBSERVACIONES_LARGAS = "Las observaciones no pueden superar 250 caracteres"
MSG_OBSERVACIONES_TEXTO = "Las observaciones deben ser texto"
MSG_INSUMOS_INVALIDOS = "Los insumos de terceros no son válidos"
MSG_FORMULA_NO_APROBADA = "La fórmula de la referencia aún no está aprobada"
MSG_FORMULA_RECHAZADA = (
    "La fórmula de la referencia fue rechazada por infracción de patente y no puede fabricarse"
)
MSG_ORDEN_NO_ENCONTRADA = "No se encontró la orden"
MSG_CAMPOS_INMUTABLES = "El tipo de producto y la referencia no se pueden modificar"
MSG_SIN_CAMBIOS = "No se indicó ningún dato a modificar"
MSG_ESTADO_MODIFICACION = "La orden ya inició su producción y no puede modificarse"
MSG_ESTADO_INICIO = "No es posible iniciar la producción de la orden en su estado actual"
MSG_ESTADO_CIERRE = "No es posible cerrar la orden en su estado actual"
MSG_CANTIDAD_PRODUCIDA_INVALIDA = (
    "La cantidad producida debe ser un número entero mayor que cero"
)
MSG_CANTIDAD_PRODUCIDA_DIFERENTE = (
    "La cantidad producida debe ser igual a la cantidad de la orden"
)
MSG_FECHA_CIERRE_INVALIDA = "La fecha de cierre no es válida (use el formato AAAA-MM-DD)"
MSG_FECHA_CIERRE_FUTURA = "La fecha de cierre no puede ser una fecha futura"

TIPOS_INSUMOS_TERCEROS = {"Motosierra", "Kit complementario"}

_FORMATO_FECHA = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


@dataclass
class DatosOrden:
    tipo_producto: TipoProducto
    referencia_material: str
    cantidad: int
    especificaciones: dict[str, Any]
    insumos_terceros: list[dict[str, Any]] = field(default_factory=list)
    observaciones: str | None = None


def _vacio(valor: Any) -> bool:
    return valor is None or (isinstance(valor, str) and not valor.strip())


def _es_entero_positivo(valor: Any) -> bool:
    return isinstance(valor, int) and not isinstance(valor, bool) and valor > 0


def _faltantes(
    tipo: Any, referencia: Any, cantidad: Any, especificaciones: Any, exigir_especificaciones: bool
) -> list[dict[str, str]]:
    campos = [
        ("tipoProducto", tipo),
        ("referenciaProducto", referencia),
        ("cantidad", cantidad),
    ]
    if exigir_especificaciones:
        campos.append(("especificaciones", especificaciones))
    return [
        {"campo": nombre, "mensaje": f"El campo {nombre} es obligatorio"}
        for nombre, valor in campos
        if _vacio(valor)
    ]


def validar_especificaciones(especificaciones: Any) -> dict[str, Any]:
    if not isinstance(especificaciones, dict):
        raise DomainError(MSG_SIN_ESPECIFICACIONES, 422)
    atributos = {
        nombre: valor
        for nombre, valor in especificaciones.items()
        if isinstance(nombre, str) and nombre.strip() and not _vacio(valor) and valor not in ({}, [])
    }
    if not atributos:
        raise DomainError(MSG_SIN_ESPECIFICACIONES, 422)
    return atributos


def validar_insumos(insumos: Any) -> list[dict[str, Any]]:
    if insumos is None:
        return []
    if not isinstance(insumos, list):
        raise DomainError(MSG_INSUMOS_INVALIDOS, 422)
    resultado: list[dict[str, Any]] = []
    for insumo in insumos:
        if (
            not isinstance(insumo, dict)
            or not isinstance(insumo.get("tipo"), str)
            or insumo["tipo"].strip() not in TIPOS_INSUMOS_TERCEROS
            or not _es_entero_positivo(insumo.get("cantidad"))
        ):
            raise DomainError(MSG_INSUMOS_INVALIDOS, 422)
        resultado.append({"tipo": insumo["tipo"].strip(), "cantidad": insumo["cantidad"]})
    return resultado


def validar_observaciones(observaciones: Any) -> str | None:
    if observaciones is None:
        return None
    if not isinstance(observaciones, str):
        raise DomainError(MSG_OBSERVACIONES_TEXTO, 422)
    if len(observaciones) > MAX_OBSERVACIONES:
        raise DomainError(MSG_OBSERVACIONES_LARGAS, 422)
    return observaciones


def validar_cantidad(cantidad: Any) -> int:
    if not _es_entero_positivo(cantidad) or cantidad > MAX_CANTIDAD_ORDEN:
        raise DomainError(MSG_CANTIDAD_INVALIDA, 422)
    return cantidad


def validar_datos_registro(
    tipo: Any,
    referencia: Any,
    cantidad: Any,
    especificaciones: Any,
    insumos_terceros: Any = None,
    observaciones: Any = None,
    exigir_especificaciones: bool = True,
) -> DatosOrden:
    """Valida el formato de los datos de entrada de HU_CSFAB_01 (sin llamar a Materiales)."""
    faltantes = _faltantes(tipo, referencia, cantidad, especificaciones, exigir_especificaciones)
    if faltantes:
        raise DomainError(MSG_DATOS_OBLIGATORIOS, 422, {"faltantes": faltantes})

    valores_tipo = {t.value for t in TipoProducto}
    if not isinstance(tipo, str) or tipo not in valores_tipo:
        raise DomainError(MSG_TIPO_INVALIDO, 422)
    if not isinstance(referencia, str) or len(referencia.strip()) > 100 or "\x00" in referencia:
        raise DomainError(MSG_REFERENCIA_INVALIDA, 422)
    cantidad = validar_cantidad(cantidad)

    atributos = validar_especificaciones(especificaciones) if exigir_especificaciones else (
        especificaciones if isinstance(especificaciones, dict) else {}
    )
    return DatosOrden(
        tipo_producto=TipoProducto(tipo),
        referencia_material=referencia.strip(),
        cantidad=cantidad,
        especificaciones=atributos,
        insumos_terceros=validar_insumos(insumos_terceros),
        observaciones=validar_observaciones(observaciones),
    )


def validar_formula_aprobada(estado: Any) -> None:
    """Regla 3.1: solo se fabrica con fórmula APROBADA."""
    if estado == EstadoFormula.APROBADA.value:
        return
    if estado == EstadoFormula.RECHAZADA_POR_INFRACCION.value:
        raise DomainError(MSG_FORMULA_RECHAZADA, 409)
    raise DomainError(MSG_FORMULA_NO_APROBADA, 409)


@dataclass
class DatosCierre:
    cantidad_producida: int
    fecha_cierre: date


def _parsear_fecha(valor: Any) -> date:
    if not isinstance(valor, str) or not _FORMATO_FECHA.fullmatch(valor.strip()):
        raise DomainError(MSG_FECHA_CIERRE_INVALIDA, 422)
    try:
        return date.fromisoformat(valor.strip())
    except ValueError as exc:
        raise DomainError(MSG_FECHA_CIERRE_INVALIDA, 422) from exc


def validar_datos_cierre(
    cantidad_producida: Any,
    fecha_cierre: Any,
    cantidad_orden: int,
    hoy: date,
) -> DatosCierre:
    """Valida el body de HU_CSFAB_02 (todo 422). `hoy` es la fecha actual de negocio."""
    faltantes = [
        {"campo": nombre, "mensaje": f"El campo {nombre} es obligatorio"}
        for nombre, valor in (
            ("cantidadProducida", cantidad_producida),
            ("fechaCierre", fecha_cierre),
        )
        if _vacio(valor)
    ]
    if faltantes:
        raise DomainError(MSG_DATOS_OBLIGATORIOS, 422, {"faltantes": faltantes})

    if not _es_entero_positivo(cantidad_producida):
        raise DomainError(MSG_CANTIDAD_PRODUCIDA_INVALIDA, 422)
    if cantidad_producida != cantidad_orden:
        raise DomainError(MSG_CANTIDAD_PRODUCIDA_DIFERENTE, 422)

    fecha = _parsear_fecha(fecha_cierre)
    if fecha > hoy:
        raise DomainError(MSG_FECHA_CIERRE_FUTURA, 422)
    return DatosCierre(cantidad_producida=cantidad_producida, fecha_cierre=fecha)

@dataclass(frozen=True)
class FiltrosOrdenes:
    estado: EstadoFabricacion | None
    tipo: TipoProducto | None
    referencia: str | None
    desde: datetime | None
    hasta_exclusiva: datetime | None
    urgencia: bool
