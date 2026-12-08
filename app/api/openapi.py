"""Examples and response metadata for the public OpenAPI document."""

from typing import Any

CADENA = {
    "tipoProducto": "Cadena", "referenciaProducto": "PT-00001",
    "cantidad": 2, "especificaciones": {"paso": "3/8", "calibre": "0.050"},
}
CUCHILLA = {
    "tipoProducto": "Cuchilla", "referenciaProducto": "PT-00002", "formulaId": "form-042",
    "cantidad": 2, "especificaciones": {"espesor": "2 mm"},
}
REGISTRO_EJEMPLOS = {
    "cadena": {"summary": "Orden de ensamblaje de cadena", "value": CADENA},
    "cuchilla": {"summary": "Orden de fabricación de cuchilla", "value": CUCHILLA},
}
ACTUALIZACION = {"cantidad": 3, "observaciones": "Verificar acabado"}
CIERRE = {"cantidadProducida": 2, "fechaCierre": "2026-12-07"}
ORDEN_ID = "ORD-000123"
ALERTA_ID = "123e4567-e89b-42d3-a456-426614174000"
FECHA = "2026-12-07T15:00:00Z"
RESUMEN = {
    "id": ORDEN_ID, "tipoProducto": "Cuchilla", "referenciaProducto": "PT-00002",
    "cantidad": 2, "estado": "Registrada", "fechaRegistro": FECHA,
}
ORDEN = {
    "id": ORDEN_ID, "referencia_material": "PT-00002", "tipo_producto": "Cuchilla",
    "cantidad": 2, "observaciones": None, "estado": "En Proceso", "sincronizacion": "Pendiente",
    "formula_version": "2", "created_at": FECHA, "started_at": FECHA, "closed_at": None,
    "sync_attempts": 0, "especificaciones": {"espesor": "2 mm"}, "insumos_terceros": [],
}
MOVIMIENTO = {"codigoMaterial": "MP-00001", "descripcion": "Acero", "cantidad": "6", "unidadMedida": "g"}
DETALLE = {
    **ORDEN, "tipoProducto": "Cuchilla", "referenciaProducto": "PT-00002", "fechaRegistro": FECHA,
    "formulaId": "form-042", "insumosTerceros": [], "sincronizacionInventario": "Pendiente",
    "materialesPrevistos": [MOVIMIENTO], "materialesConsumidos": [],
    "movimientosInventario": {
        "modo": None, "estadoIngreso": None, "estadoSalida": None,
        "lineasPendientes": [], "lineasInciertas": [], "lineasSinEvidencia": [], "lineasRechazadas": [],
    },
}
ALERTA = {
    "id": ALERTA_ID, "productoId": "PT-00001", "nombre": "Cadena diamantada",
    "stockActual": 2, "stockMinimo": 10, "fechaRegistro": "2026-12-01T15:30:00Z", "leida": False,
}
ERROR_SCHEMA = {
    "type": "object", "required": ["detail"],
    "properties": {"detail": {"type": "string"}},
    "additionalProperties": True,
}
ERROR_ENTRADA_SCHEMA = {
    "type": "object", "required": ["detail"],
    "properties": {"detail": {
        "type": "array", "items": {
            "type": "object", "required": ["loc", "msg", "type"],
            "properties": {
                "loc": {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
                "msg": {"type": "string"}, "type": {"type": "string"},
            },
            "additionalProperties": True,
        },
    }},
}


def ejemplo(valor: dict[str, Any]) -> dict[str, Any]:
    return {"content": {"application/json": {"example": valor}}}


def error(descripcion: str, detalle: str, **extras: Any) -> dict[str, Any]:
    return {
        "description": descripcion,
        "content": {"application/json": {
            "schema": ERROR_SCHEMA, "example": {"detail": detalle, **extras},
        }},
    }


def entrada_invalida(descripcion: str, detalle: str, **extras: Any) -> dict[str, Any]:
    respuesta = error(descripcion, detalle, **extras)
    contenido = respuesta["content"]["application/json"]
    contenido["schema"] = {"oneOf": [ERROR_SCHEMA, ERROR_ENTRADA_SCHEMA]}
    return respuesta


ERRORES_JWT: dict[int | str, dict[str, Any]] = {
    401: error("JWT ausente o inválido", "Acceso no autorizado"),
    403: error("Rol o identidad sin permiso", "No tiene autorización para realizar esta operación"),
}
ERROR_INTERNO = error(
    "Error inesperado", "La operación no pudo completarse, intente nuevamente más tarde",
)
