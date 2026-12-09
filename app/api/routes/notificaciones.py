import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query, Request, Response
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api import openapi as docs
from app.api.dependencies import get_fabricacion_service
from app.application.schemas.fabricacion_schema import (
    FabricacionRegistrada,
    NotificacionFabricacionRequest,
)
from app.application.schemas.notificacion_schema import (
    FiltrosNotificacionesStock,
    NotificacionCallback,
    NotificacionesStockListado,
)
from app.application.services.fabricacion_service import (
    MSG_NOTIFICACIONES_NO_DISPONIBLE,
    FabricacionService,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.core.security import require_roles
from app.infrastructure.database.connection import get_db
from app.infrastructure.database.models import NotificacionCallbackModel

router = APIRouter(tags=["Notificaciones"])
_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


@router.get(
    "/fabricaciones/notificaciones/stock-bajo", response_model=NotificacionesStockListado,
    summary="Listar alertas de bajo stock",
    description=(
        "Rol `GERENTE_FABRICACION`. Ordena las alertas por stock actual dividido por el mínimo. "
        "En HTTP consulta el listado paginado de Notificaciones sin requerir un callback registrado; "
        "en mock devuelve el escenario local."
    ),
    responses={
        200: docs.ejemplo({"items": [docs.ALERTA]}),
        **docs.ERRORES_JWT,
        422: docs.entrada_invalida("Filtros o rango UTC inválidos", "La fecha de inicio no puede ser posterior a la fecha de fin"),
        503: docs.error(
            "Notificaciones no disponible, respuesta inválida o urgencia indeterminada",
            MSG_NOTIFICACIONES_NO_DISPONIBLE, notificacionId=docs.ALERTA_ID, motivo="El stock mínimo es cero",
        ),
    },
)
async def listar_notificaciones_stock(
    filtros: Annotated[FiltrosNotificacionesStock, Query()],
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("GERENTE_FABRICACION")),
) -> NotificacionesStockListado:
    try:
        return await service.listar_notificaciones_stock(filtros)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc


@router.patch(
    "/fabricaciones/notificaciones/{id}/leida", status_code=204,
    summary="Marcar una notificación como leída",
    description=(
        "Rol `GERENTE_FABRICACION`. Operación idempotente sin cuerpo. En HTTP confirma la lectura "
        "con Notificaciones sin requerir un callback y en mock actualiza el escenario en memoria. La lectura no registra "
        "atención ni resuelve la alerta."
    ),
    responses={
        204: {"description": "Notificación leída, incluida una lectura previamente registrada"},
        **docs.ERRORES_JWT,
        404: docs.error("UUID no visible para Fabricación", "Notificación no encontrada"),
        503: docs.error("Fallo de Notificaciones o lectura no confirmada", MSG_NOTIFICACIONES_NO_DISPONIBLE),
    },
)
async def marcar_notificacion_leida(
    id: Annotated[UUID, Path(description="UUID de la notificación", examples=[docs.ALERTA_ID])],
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("GERENTE_FABRICACION")),
) -> Response:
    await service.marcar_notificacion_leida(id)
    return Response(status_code=204)


@router.post(
    "/fabricaciones/desde-notificacion", status_code=201,
    summary="Registrar desde una alerta",
    description=(
        "Rol `GERENTE_FABRICACION`. Requiere una alerta vigente dirigida a Fabricación. Consulta "
        "existencias y umbral actuales en Inventario, redondea el déficit hacia arriba y descuenta "
        "la cobertura de órdenes abiertas aptas para producir la referencia en el modo activo. "
        "Las cadenas bloqueadas no cuentan. El flujo HTTP no requiere un callback. El plan técnico solo está disponible "
        "para el escenario mock. Tras guardar intenta marcar la notificación como leída. Si la lectura "
        "falla, la orden permanece registrada y puede consultarse sin volver a crearla."
    ),
    responses={
        201: docs.ejemplo({
            "mensaje": "Orden de fabricación registrada correctamente", "id": docs.ORDEN_ID, "estado": "Registrada",
        }),
        **docs.ERRORES_JWT,
        404: docs.error("UUID ausente del listado visible", "Notificación no encontrada"),
        409: docs.error(
            "Alerta usada, demanda cubierta o producto ya repuesto",
            "Ya existe una orden en curso que cubre la demanda de este producto",
            ordenId=docs.ORDEN_ID, ordenesId=[docs.ORDEN_ID], notificacionId=docs.ALERTA_ID,
            puedeMarcarComoAtendida=False,
        ),
        422: docs.entrada_invalida(
            "UUID inválido, alerta incompatible o no vigente, producto inválido o plan no disponible",
            "No fue posible obtener los datos de la orden desde la notificación",
            productoId="PT-00001", datosRequeridos=["tipoProducto", "especificaciones"],
        ),
        500: docs.ERROR_INTERNO,
        503: docs.error("Fallo de Notificaciones o Inventario", MSG_NOTIFICACIONES_NO_DISPONIBLE),
    },
)
async def desde_notificacion(
    data: Annotated[NotificacionFabricacionRequest, Body(openapi_examples={
        "mock": {"summary": "Alerta del escenario mock", "value": {"notificacionId": docs.ALERTA_ID}},
    })],
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("GERENTE_FABRICACION")),
) -> FabricacionRegistrada:
    try:
        entity = await service.registrar_desde_notificacion(data.notificacion_id)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(
            "La operación no pudo completarse, intente nuevamente más tarde",
            500,
        ) from exc

    return FabricacionRegistrada(
        mensaje="Orden de fabricación registrada correctamente",
        id=entity.id,
        estado=entity.estado,
    )


@router.post(
    "/notificaciones/callbacks", status_code=204,
    summary="Recibir un callback firmado",
    description=(
        "Autenticación HMAC con el secreto de callback. Se firma `X-Timestamp + '.' + cuerpo original`. "
        "La marca debe estar en UTC y a no más de cinco minutos del servidor. Un reenvío aceptado del mismo ID "
        "también devuelve 204. El receptor valida las firmas en mock y HTTP."
    ),
    openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
        "schema": NotificacionCallback.model_json_schema(),
        "examples": {
            "stock": {"summary": "Alerta de Inventario", "value": {
                "id": docs.ALERTA_ID, "tipo": "STOCK_BAJO_PRODUCTO", "equipoEmisor": "inventario",
                "equipoDestino": "fabricacion", "fechaRegistro": docs.FECHA, "mensaje": "Stock bajo",
                "datos": {"productoId": "PT-00001", "nombre": "Cadena diamantada", "stockActual": 2, "stockMinimo": 10},
            }},
            "urgente": {"summary": "Condición urgente", "value": {
                "id": docs.ALERTA_ID, "tipo": "CONDICION_URGENTE", "equipoEmisor": "fabricacion",
                "equipoDestino": "fabricacion", "fechaRegistro": docs.FECHA, "mensaje": "Parada de línea",
                "datos": {"codigoCondicion": "PARADA-01", "descripcion": "Parada de línea"},
            }},
        },
    }}}},
    responses={
        204: {"description": "Entrega aceptada o UUID ya recibido, sin cuerpo"},
        401: docs.error("Firma, marca temporal o UUID de cabecera inválidos", "Firma de notificación inválida"),
        422: docs.entrada_invalida(
            "Cabeceras ausentes o cuerpo inválido", "El cuerpo de la notificación no es válido",
        ),
        500: {"description": "Error interno de persistencia", "content": {"text/plain": {
            "schema": {"type": "string"}, "example": "Internal Server Error",
        }}},
        503: docs.error("Secreto de callback ausente", "El secreto de callback de Notificaciones no está configurado"),
    },
)
async def recibir_callback(
    request: Request,
    db: Session = Depends(get_db),
    x_notification_id: str = Header(description="UUID que debe coincidir con id en el JSON", examples=[docs.ALERTA_ID]),
    x_timestamp: str = Header(description="Fecha ISO 8601 en UTC; usa la hora actual al firmar", examples=[docs.FECHA]),
    x_signature: str = Header(description="HMAC-SHA256 hexadecimal de 64 caracteres, calculado para cada entrega"),
) -> Response:
    secret = settings.notificaciones_callback_secret.get_secret_value()
    if not secret:
        raise HTTPException(
            status_code=503,
            detail="El secreto de callback de Notificaciones no está configurado",
        )

    try:
        timestamp = datetime.fromisoformat(x_timestamp)
    except ValueError as exc:
        raise HTTPException(status_code=401, detail="Firma de notificación inválida") from exc
    if timestamp.tzinfo is None or timestamp.utcoffset() != timedelta(0):
        raise HTTPException(status_code=401, detail="Firma de notificación inválida")
    if abs(datetime.now(UTC) - timestamp) > timedelta(minutes=5):
        raise HTTPException(status_code=401, detail="Firma de notificación inválida")

    body = await request.body()
    if not _valid_signature(secret, x_timestamp, body, x_signature):
        raise HTTPException(status_code=401, detail="Firma de notificación inválida")

    try:
        notification = NotificacionCallback.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="El cuerpo de la notificación no es válido") from exc

    notification_id = str(notification.id)
    if x_notification_id.lower() != notification_id:
        raise HTTPException(status_code=401, detail="Firma de notificación inválida")

    db.add(
        NotificacionCallbackModel(
            id=notification_id,
            payload=notification.model_dump(mode="json", by_alias=True),
        )
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        if db.get(NotificacionCallbackModel, notification_id) is None:
            raise

    return Response(status_code=204)


def _valid_signature(secret: str, timestamp: str, body: bytes, signature: str) -> bool:
    if not _HEX_SHA256.fullmatch(signature):
        return False
    signed_content = timestamp.encode("utf-8") + b"." + body
    expected = hmac.new(secret.encode("utf-8"), signed_content, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature.lower())
