import hashlib
import hmac
import re
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.dependencies import get_fabricacion_service
from app.application.schemas.fabricacion_schema import (
    FabricacionRegistrada,
    NotificacionFabricacionRequest,
)
from app.application.schemas.notificacion_schema import NotificacionCallback
from app.application.services.fabricacion_service import FabricacionService
from app.core.config import settings
from app.core.exceptions import DomainError
from app.core.security import require_roles
from app.infrastructure.database.connection import get_db
from app.infrastructure.database.models import NotificacionCallbackModel

router = APIRouter(tags=["Notificaciones"])
_HEX_SHA256 = re.compile(r"^[0-9a-fA-F]{64}$")


@router.get("/notificaciones/estado", status_code=200)
async def consultar_notificaciones_bajo_stock(
    leida: bool | None = None,
    desde: datetime | None = None,
    hasta: datetime | None = None,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("GERENTE_FABRICACION")),
) -> dict:
    return await service.consultar_notificaciones_bajo_stock(
        leida=leida,
        desde=desde,
        hasta=hasta,
    )


@router.patch(
    "/notificaciones/estado/{notificacion_id}/leida",
    status_code=200,
)
async def marcar_notificacion_leida(
    notificacion_id: UUID,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("GERENTE_FABRICACION")),
) -> dict:
    return await service.marcar_notificacion_leida(
        notificacion_id
    )


@router.post("/fabricaciones/desde-notificacion", status_code=201)
async def desde_notificacion(
    data: NotificacionFabricacionRequest,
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


@router.patch(
    "/fabricaciones/desde-notificacion/{notificacion_id}/atendida",
    status_code=200,
)
async def marcar_notificacion_atendida(
    notificacion_id: UUID,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("GERENTE_FABRICACION")),
) -> dict:
    try:
        return await service.marcar_notificacion_atendida(
            notificacion_id
        )

    except DomainError:
        raise

    except Exception as exc:
        raise DomainError(
            "La operación no pudo completarse, intente nuevamente más tarde",
            500,
        ) from exc


@router.post("/notificaciones/callbacks", status_code=204)
async def recibir_callback(
    request: Request,
    db: Session = Depends(get_db),
    x_notification_id: str = Header(),
    x_timestamp: str = Header(),
    x_signature: str = Header(),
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
