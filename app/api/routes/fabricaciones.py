import logging
import re
from traceback import extract_tb
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query
from fastapi.responses import JSONResponse

from app.api import openapi as docs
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
logger = logging.getLogger(__name__)

PATRON_ORDEN_ID = (
    r"^(?:ORD-\d{6,}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-"
    r"[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$"
)
OrdenId = Annotated[str, Path(pattern=PATRON_ORDEN_ID, description="Identificador ORD o UUID histórico", examples=[docs.ORDEN_ID])]


# Para cierre/sincronización un id que no existe (aunque no tenga el formato ORD-nnnnnn)
# debe responder 404 "No se encontró la orden", no un 422 de formato.
OrdenIdExistente = Annotated[
    str,
    Path(min_length=1, max_length=100, description="Identificador ORD o UUID histórico", examples=[docs.ORDEN_ID]),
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
    summary="Registrar una orden",
    description=(
        "Rol `FABRICANTE`. En HTTP se verifica el producto terminado en Inventario. "
        "La cuchilla requiere `formulaId` de una fórmula APROBADA; la cadena se registra sin fórmula. "
        "En mock las dependencias son simuladas. El fabricante se asigna desde `sub`."
    ),
    openapi_extra={"requestBody": {"required": True}},
    responses={
        201: docs.ejemplo({
            "mensaje": "Orden de fabricación registrada correctamente", "id": docs.ORDEN_ID, "estado": "Registrada",
        }),
        **docs.ERRORES_JWT,
        404: docs.error("Fórmula de cuchilla inexistente", "No existe una fórmula para esa referencia"),
        409: docs.error("Fórmula no aprobada o no confirmada", "La fórmula de la referencia aún no está aprobada"),
        422: docs.entrada_invalida(
            "Cuerpo inválido o datos de registro incompatibles", "Faltan datos obligatorios",
            faltantes=[{"campo": "formulaId", "mensaje": "El campo formulaId es obligatorio"}],
        ),
        500: docs.ERROR_INTERNO,
        503: docs.error("Fallo de Materiales o Inventario", MSG_MATERIALES_NO_DISPONIBLE),
    },
)
async def registrar(
    data: Annotated[FabricacionCreate | None, Body(openapi_examples=docs.REGISTRO_EJEMPLOS)] = None,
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


@router.patch(
    "/{fabricacion_id}", response_model=ModificacionResult,
    summary="Modificar una orden",
    description=(
        "Roles `FABRICANTE` y `GERENTE_FABRICACION`. Solo en Registrada o Validada. "
        "Envía al menos un campo editable. El ID, tipo, referencia y fórmula son inmutables. "
        "Los cambios productivos invalidan la validación previa; las observaciones por sí solas conservan el estado."
    ),
    openapi_extra={"requestBody": {"required": True}},
    responses={
        200: docs.ejemplo({
            "mensaje": "Orden de fabricación modificada correctamente", "id": docs.ORDEN_ID, "estado": "Registrada",
        }),
        **docs.ERRORES_JWT,
        404: docs.error("Orden inexistente", "No se encontró la orden"),
        409: docs.error("Estado incompatible o edición concurrente", "La orden fue actualizada por otra solicitud"),
        422: docs.entrada_invalida("Identificador o edición inválidos", "No se indicó ningún dato a modificar"),
        500: docs.ERROR_INTERNO,
    },
)
def modificar(
    fabricacion_id: OrdenId,
    data: Annotated[FabricacionUpdate | None, Body(openapi_examples={"edicion": {"value": docs.ACTUALIZACION}})] = None,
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
    "/{fabricacion_id}/validacion", response_model=ValidacionResult,
    summary="Validar disponibilidad de materiales",
    description=(
        "Roles `FABRICANTE` y `GERENTE_FABRICACION`. Solo en Registrada. "
        "Verifica el plan decimal contra existencias sin reservar ni descontar. "
        "Las cadenas sin plan de ensamblaje se bloquean; en mock las existencias son simuladas."
    ),
    responses={
        200: docs.ejemplo({
            "mensaje": "Materiales disponibles: la orden puede iniciar su fabricación",
            "id": docs.ORDEN_ID, "estado": "Validada",
        }),
        **docs.ERRORES_JWT,
        404: docs.error("Orden o fórmula inexistente", "No se encontró la orden"),
        409: {
            "model": ValidacionError,
            "description": "Faltantes, plan incompatible, cambio concurrente o ensamblaje bloqueado",
            **docs.ejemplo({
                "detail": "Materiales insuficientes para fabricar la orden",
                "faltantes": [{"codigoMaterial": "MP-00001", "requerido": 6, "disponible": 4, "faltante": 2}],
            }),
        },
        500: docs.ERROR_INTERNO,
        503: docs.error("Fallo de Materiales o Inventario", MSG_MATERIALES_NO_DISPONIBLE),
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
    summary="Iniciar producción",
    description=(
        "Rol `FABRICANTE` asignado a la orden o `GERENTE_FABRICACION`. "
        "Exige Validada y una fórmula aprobada y coherente con el plan previo. "
        "En HTTP se exige evidencia de validación HTTP. El ensamblaje nuevo sigue bloqueado."
    ),
    responses={
        200: docs.ejemplo({**docs.ORDEN, "mensaje": "La orden quedó en producción"}),
        **docs.ERRORES_JWT,
        404: docs.error("Orden o fórmula inexistente", "Fabricación no encontrada"),
        409: docs.error("Transición, fórmula o ensamblaje bloqueado", "La fórmula requiere volver a validar la orden"),
        500: docs.ERROR_INTERNO,
        503: docs.error("Fallo de Materiales", MSG_MATERIALES_NO_DISPONIBLE),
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
    summary="Consultar la fórmula de una orden",
    description=(
        "Roles `FABRICANTE`, `GERENTE_FABRICACION` y `ENCARGADO_ENSAMBLAJE`. "
        "Devuelve los componentes por unidad; en mock provienen del simulador. "
        "Una cadena nueva no tiene fórmula propia."
    ),
    responses={
        200: docs.ejemplo({
            "referenciaProducto": "PT-00002",
            "insumos": [{
                "codigoMaterial": "MP-00001", "descripcion": "Acero", "cantidadPorUnidad": 3, "unidadMedida": "g",
            }],
        }),
        **docs.ERRORES_JWT,
        404: docs.error("Orden o fórmula inexistente", "Las cadenas se ensamblan y no tienen fórmula propia"),
        409: docs.error("Fórmula incompleta o ambigua", "La fórmula está incompleta"),
        503: docs.error("Fallo de Materiales", MSG_MATERIALES_NO_DISPONIBLE),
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
    "/{fabricacion_id}/cierre", response_model=CierreResult,
    summary="Cerrar una orden",
    description=(
        "Rol `FABRICANTE`. Cierre irreversible en En Proceso, por la cantidad original y con fecha no futura. "
        "El 200 puede indicar sincronización pendiente; en mock los movimientos son simulados. "
        "El ensamblaje sin plan y las operaciones incompatibles con el modo de producción se bloquean."
    ),
    openapi_extra={"requestBody": {"required": True}},
    responses={
        200: {"description": "Orden cerrada; el estado de Inventario puede quedar pendiente", **docs.ejemplo({
            **docs.ORDEN, "estado": "Cerrada", "sincronizacion": "No Sincronizado",
            "closed_at": docs.FECHA, "sync_attempts": 1, "mensaje": MSG_CIERRE_PENDIENTE,
            **docs.CIERRE, "fechaRegistro": docs.FECHA,
        })},
        **docs.ERRORES_JWT,
        404: docs.error("Orden inexistente", "No se encontró la orden"),
        409: docs.error("Cierre bloqueado por estado, modo o ensamblaje", "No es posible cerrar la orden en su estado actual"),
        422: docs.entrada_invalida("Identificador o cierre inválidos", "La cantidad producida debe ser igual a la cantidad de la orden"),
        500: docs.ERROR_INTERNO,
    },
)
async def cerrar(
    fabricacion_id: OrdenIdExistente,
    data: Annotated[FabricacionCierre | None, Body(openapi_examples={"cierre": {"value": docs.CIERRE}})] = None,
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
    "/{fabricacion_id}/sincronizacion", response_model=CierreResult,
    summary="Reintentar movimientos de una orden cerrada",
    description=(
        "Roles `FABRICANTE`, `GERENTE_FABRICACION` y `ENCARGADO_ENSAMBLAJE`. "
        "Solo reenvía movimientos pendientes con evidencia suficiente. Un resultado incierto retorna 503 "
        "y requiere conciliación. El ensamblaje sin plan se bloquea; en mock los movimientos son simulados."
    ),
    responses={
        200: docs.ejemplo({
            **docs.ORDEN, "estado": "Cerrada", "sincronizacion": "Sincronizado",
            "closed_at": docs.FECHA, "sync_attempts": 2, "mensaje": MSG_SINCRONIZADA,
            **docs.CIERRE, "fechaRegistro": docs.FECHA,
        }),
        **docs.ERRORES_JWT,
        404: docs.error("Orden inexistente", "Fabricación no encontrada"),
        409: docs.error("Reintento bloqueado por estado, concurrencia o ensamblaje", "La orden no requiere sincronización"),
        500: docs.ERROR_INTERNO,
        503: docs.error(
            "Inventario no confirma movimientos o se requiere conciliación",
            "El módulo de Inventario no está disponible por el momento",
            motivo="Los movimientos requieren conciliación con Inventario",
        ),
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


@router.get(
    "", response_model=FabricacionesListado,
    summary="Listar órdenes de fabricación",
    description=(
        "Roles `FABRICANTE` y `GERENTE_FABRICACION`. Combina los filtros y devuelve 20 resultados por página. "
        "El modo urgencia ordena Registradas y Validadas por existencias antes de paginar; en mock son simuladas."
    ),
    responses={
        200: docs.ejemplo({"items": [docs.RESUMEN], "pagina": 1, "tamano": 20, "total": 1}),
        **docs.ERRORES_JWT,
        422: docs.entrada_invalida("Filtros inválidos", "La fecha de inicio no puede ser posterior a la fecha de fin"),
        500: docs.ERROR_INTERNO,
        503: docs.error("Inventario no disponible en modo urgencia", "El módulo de Inventario no está disponible por el momento"),
    },
)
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


@router.get(
    "/{fabricacion_id}", response_model=FabricacionDetalle,
    summary="Consultar el detalle de una orden",
    description=(
        "Roles `FABRICANTE`, `GERENTE_FABRICACION` y `ENCARGADO_ENSAMBLAJE`. "
        "Lee la evidencia persistida en ambos modos. Distingue el plan de los consumos confirmados "
        "y conserva los nombres heredados junto con los nombres camelCase."
    ),
    responses={
        200: docs.ejemplo(docs.DETALLE),
        **docs.ERRORES_JWT,
        404: docs.error("Orden inexistente", "No se encontró la orden"),
        422: docs.entrada_invalida("Identificador o tipoInsumo inválidos", "El tipo de insumo no es válido"),
        500: docs.ERROR_INTERNO,
    },
)
async def detalle(
    fabricacion_id: Annotated[str, Path(description="Identificador ORD o UUID histórico", examples=[docs.ORDEN_ID])],
    tipo_insumo: Annotated[str | None, Query(alias="tipoInsumo", description="Filtra terceros por Motosierra o Kit complementario", examples=["Motosierra"])] = None,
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
        causa = exc.__cause__ or exc
        # Las excepciones de la base de datos pueden incluir SQL y parámetros sensibles.
        traza = " -> ".join(f"{marco.name}:{marco.lineno}" for marco in extract_tb(exc.__traceback__))
        logger.error("Fallo inesperado en HU07 (%s, causa %s). Traza: %s",
                     type(exc).__name__, type(causa).__name__, traza)
        raise DomainError(MSG_ERROR_INESPERADO, 500) from exc
