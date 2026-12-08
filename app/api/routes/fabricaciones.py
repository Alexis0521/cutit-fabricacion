import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.responses import JSONResponse

from app.api.dependencies import get_fabricacion_service
from app.application.schemas.fabricacion_schema import (
    CierreResult,
    ConsultaFabricaciones,
    FabricacionCierre,
    FabricacionCreate,
    FabricacionDetalle,
    FabricacionesListado,
    FabricacionRead,
    FabricacionRegistrada,
    FabricacionUpdate,
    FormulaRead,
    InicioResult,
    ModificacionResult,
    ValidacionError,
    ValidacionResult,
)
from app.application.services.fabricacion_service import (
    MSG_MATERIALES_NO_DISPONIBLE,
    FabricacionService,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.core.security import require_roles
from app.domain.enums.estados import EstadoSincronizacion

router = APIRouter(prefix="/fabricaciones", tags=["Fabricaciones"])

PATRON_ORDEN_ID = (
    r"^(?:ORD-\d{6,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
OrdenId = Annotated[str, Path(pattern=PATRON_ORDEN_ID, description="Ej.: ORD-000123")]


# Para cierre/sincronización un id que no existe (aunque no tenga el formato ORD-nnnnnn)
# debe responder 404 "No se encontró la orden", no un 422 de formato.
OrdenIdExistente = Annotated[
    str,
    Path(min_length=1, max_length=100, description="Ej.: ORD-000123"),
]

MSG_ERROR_INESPERADO = "La operación no pudo completarse, intente nuevamente más tarde"
MSG_CIERRE_SINCRONIZADO = (
    "Orden cerrada correctamente: inventario de producto terminado actualizado "
    "y materiales descontados"
)
MSG_CIERRE_PENDIENTE = "Orden cerrada; pendiente de sincronización con Inventario"
MSG_SINCRONIZADA = "Orden sincronizada con Inventario"


@router.post(
    "", response_model=FabricacionRegistrada, status_code=201,
    openapi_extra={"requestBody": {"required": True}},
    responses={
        404: {"description": "Fórmula de cuchilla inexistente"},
        409: {"description": "La fórmula no está aprobada o no se pudo confirmar"},
        503: {"description": "Materiales o Inventario no está disponible"},
    },
)
async def registrar(
    data: FabricacionCreate | None = None,
    service: FabricacionService = Depends(get_fabricacion_service),
    usuario: dict = Depends(require_roles("FABRICANTE")),
) -> FabricacionRegistrada:
    fabricante_id = usuario.get("sub")
    if not isinstance(fabricante_id, str) or not fabricante_id.strip():
        raise HTTPException(
            status_code=403,
            detail="El token no identifica al fabricante",
        )

    try:
        entity = await service.registrar(
            data if data is not None else FabricacionCreate(),
            fabricante_id=fabricante_id,
        )
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(
            "La operación no pudo completarse, intente nuevamente más tarde", 500
        ) from exc

    return FabricacionRegistrada(
        mensaje="Orden de fabricación registrada correctamente",
        id=entity.id,
        estado=entity.estado,
    )


@router.patch("/{fabricacion_id}", response_model=ModificacionResult)
def modificar(
    fabricacion_id: OrdenId,
    data: FabricacionUpdate | None = None,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(
        require_roles("FABRICANTE", "GERENTE_FABRICACION")
    ),
) -> ModificacionResult:
    try:
        fabricacion = service.modificar(fabricacion_id, data if data is not None else FabricacionUpdate())

    except DomainError:
        raise

    except Exception as exc:
        raise DomainError(
            "La operación no pudo completarse, intente nuevamente más tarde",
            500,
        ) from exc

    return ModificacionResult(
        mensaje="Orden de fabricación modificada correctamente",
        id=fabricacion.id,
        estado=fabricacion.estado,
    )


@router.post(
    "/{fabricacion_id}/validacion",
    response_model=ValidacionResult,
    responses={
        404: {"description": "Orden o fórmula inexistente"},
        409: {"model": ValidacionError, "description": "Faltantes, datos incompatibles o ensamblaje bloqueado"},
        503: {"description": "Materiales o Inventario no está disponible"},
    },
)
async def validar(
    fabricacion_id: OrdenId,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles(
        "FABRICANTE", "GERENTE_FABRICACION"
    )),
    ) -> ValidacionResult | JSONResponse:

    try:
        fabricacion, faltantes = await service.validar(
            fabricacion_id
        )

    except DomainError:
        raise

    except Exception as exc:
        raise DomainError(
            "La operación no pudo completarse, intente nuevamente más tarde",
            500,
        ) from exc

    if faltantes:
        return JSONResponse(
            status_code=409,
            content={
                "detail": "Materiales insuficientes para fabricar la orden",
                "faltantes": faltantes,
            },
        )

    return ValidacionResult(
        mensaje="Materiales disponibles: la orden puede iniciar su fabricación",
        id=fabricacion.id,
        estado=fabricacion.estado,
    )


@router.patch(
    "/{fabricacion_id}/inicio", response_model=InicioResult,
    responses={
        404: {"description": "Orden o fórmula inexistente"},
        409: {"description": "Transición, fórmula o ensamblaje bloqueado"},
        503: {"description": "Materiales no está disponible"},
    },
)
async def iniciar(
    fabricacion_id: OrdenId,
    service: FabricacionService = Depends(get_fabricacion_service),
    usuario: dict = Depends(
        require_roles("FABRICANTE", "GERENTE_FABRICACION")
    ),
) -> InicioResult:
    try:
        fabricacion = await service.iniciar(fabricacion_id, usuario)

    except DomainError:
        raise

    except Exception as exc:
        raise DomainError(
            "La operación no pudo completarse, intente nuevamente más tarde",
            500,
        ) from exc

    return InicioResult(
        **FabricacionRead.model_validate(fabricacion).model_dump(),
        mensaje="La orden quedó en producción",
    )


@router.get(
    "/{fabricacion_id}/formula", response_model=FormulaRead,
    responses={
        404: {"description": "Orden o fórmula inexistente, incluido ensamblaje sin fórmula propia"},
        409: {"description": "Fórmula incompleta o ambigua"},
        503: {"description": "Materiales no está disponible"},
    },
)
async def formula(
    fabricacion_id: OrdenId,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("FABRICANTE", "GERENTE_FABRICACION", "ENCARGADO_ENSAMBLAJE")),
) -> FormulaRead:
    try:
        return FormulaRead.model_validate(await service.formula(fabricacion_id))
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc


@router.post(
    "/{fabricacion_id}/cierre",
    response_model=CierreResult,
    summary="Cerrar una orden de fabricación (HU_CSFAB_02)",
    responses={
        200: {"description": "Orden cerrada, con sincronización confirmada o pendiente"},
        404: {"description": "Orden inexistente"},
        409: {"description": "Cierre bloqueado por estado, modo o plan de ensamblaje"},
    },
)
async def cerrar(
    fabricacion_id: OrdenIdExistente,
    data: FabricacionCierre | None = None,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("FABRICANTE")),
) -> CierreResult:
    try:
        fabricacion = await service.cerrar(fabricacion_id, data)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(MSG_ERROR_INESPERADO, 500) from exc

    sincronizada = fabricacion.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    return CierreResult(
        mensaje=MSG_CIERRE_SINCRONIZADO if sincronizada else MSG_CIERRE_PENDIENTE,
        **FabricacionRead.model_validate(fabricacion).model_dump(),
        cantidadProducida=fabricacion.cantidad_producida,
        fechaCierre=fabricacion.fecha_cierre,
        fechaRegistro=fabricacion.closed_at,
    )


@router.post(
    "/{fabricacion_id}/sincronizacion",
    response_model=CierreResult,
    summary="Reintentar la sincronización de una orden cerrada con Inventario",
    responses={
        404: {"description": "Orden inexistente"},
        409: {"description": "Reintento bloqueado por estado o plan de ensamblaje"},
        503: {"description": "Inventario no confirma movimientos o se requiere conciliación"},
    },
)
async def sincronizar(
    fabricacion_id: OrdenIdExistente,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(
        require_roles("ENCARGADO_ENSAMBLAJE", "GERENTE_FABRICACION", "FABRICANTE")
    ),
) -> CierreResult:
    try:
        fabricacion = await service.sincronizar(fabricacion_id)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(MSG_ERROR_INESPERADO, 500) from exc

    return CierreResult(
        **FabricacionRead.model_validate(fabricacion).model_dump(),
        mensaje=MSG_SINCRONIZADA,
        cantidadProducida=fabricacion.cantidad_producida,
        fechaCierre=fabricacion.fecha_cierre,
        fechaRegistro=fabricacion.closed_at,
    )


@router.get("", response_model=FabricacionesListado)
async def listar(
    consulta: Annotated[ConsultaFabricaciones, Query()],
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("FABRICANTE", "GERENTE_FABRICACION")),
) -> FabricacionesListado:
    try:
        pagina, filtros = consulta.validar_filtros(settings.utc_offset_hours)
        return await service.listar(pagina, filtros)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(MSG_ERROR_INESPERADO, 500) from exc


@router.get("/{fabricacion_id}", response_model=FabricacionDetalle)
async def detalle(
    fabricacion_id: str,
    tipo_insumo: Annotated[str | None, Query(alias="tipoInsumo")] = None,
    service: FabricacionService = Depends(get_fabricacion_service),
    _: dict = Depends(require_roles("FABRICANTE", "GERENTE_FABRICACION", "ENCARGADO_ENSAMBLAJE")),
) -> FabricacionDetalle:
    if not re.fullmatch(PATRON_ORDEN_ID, fabricacion_id):
        raise DomainError("El identificador de la orden no tiene un formato válido", 422)
    try:
        return service.detalle(fabricacion_id, tipo_insumo)
    except DomainError:
        raise
    except Exception as exc:
        raise DomainError(MSG_ERROR_INESPERADO, 500) from exc
