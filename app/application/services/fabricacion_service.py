import math
import re
from base64 import urlsafe_b64encode
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.application.schemas.fabricacion_schema import (
    FabricacionCierre,
    FabricacionCreate,
    FabricacionUpdate,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, EstadoFormula, EstadoSincronizacion
from app.domain.validators import (
    MSG_ORDEN_NO_ENCONTRADA,
    MSG_REFERENCIA_INVALIDA,
    validar_datos_cierre,
    validar_datos_registro,
    validar_formula_aprobada,
)
from app.infrastructure.external.inventario_client import (
    MATERIA_PRIMA,
    PRODUCTO_TERMINADO,
    TERCERO,
    InventarioClient,
)
from app.infrastructure.external.materiales_client import MaterialesClient
from app.infrastructure.external.notificaciones_client import NotificacionesClient
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository

MAX_LINEAS_SALIDA = 50

MSG_MATERIALES_NO_DISPONIBLE = "El módulo de Materiales no está disponible por el momento"
MSG_NOTIFICACIONES_NO_DISPONIBLE = (
    "El módulo de Notificaciones no está disponible por el momento"
)
MSG_DATOS_NOTIFICACION_INVALIDOS = (
    "No fue posible obtener los datos de la orden desde la notificación"
)


def _hoy() -> date:
    return datetime.now(timezone(timedelta(hours=settings.utc_offset_hours))).date()


class FabricacionService:
    def __init__(self, db: Session):
        self.repo = FabricacionRepository(db)
        self.materiales = MaterialesClient()
        self.inventario = InventarioClient()
        self.notificaciones = NotificacionesClient()

    async def consultar_notificaciones_bajo_stock(
        self,
        leida: bool | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
    ) -> dict:

        for fecha in (desde, hasta):
            if fecha is not None and (
                fecha.tzinfo is None
                or fecha.utcoffset() != timedelta(0)
            ):
                raise DomainError(
                    "Las fechas deben estar en formato UTC",
                    422,
                )

        if desde is not None and hasta is not None and desde > hasta:
            raise DomainError(
                "La fecha de inicio no puede ser posterior a la fecha de fin",
                422,
            )

        try:
            notificaciones = await self.notificaciones.consultar_bajo_stock(
                leida=leida,
                desde=desde,
                hasta=hasta,
            )

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                raise DomainError("Acceso denegado", 401) from exc

            if exc.response.status_code == 422:
                raise DomainError(
                    "Los datos enviados no cumplen las reglas establecidas",
                    422,
                ) from exc

            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
            ) from exc

        except Exception as exc:
            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
            ) from exc

        try:
            items = []

            for item in notificaciones:
                if (
                    item.get("tipo") != "STOCK_BAJO_PRODUCTO"
                    or item.get("destino") != "fabricacion"
                ):
                    continue

                actual = item.get("stockActual")
                minimo = item.get("stockMinimo")

                if (
                    type(actual) is not int
                    or type(minimo) is not int
                    or actual < 0
                    or minimo < 0
                ):
                    raise ValueError("Datos de stock inválidos")

                UUID(str(item["id"]))

                if (
                    not isinstance(item["productoId"], str)
                    or not item["productoId"].strip()
                    or not isinstance(item["nombre"], str)
                    or not item["nombre"].strip()
                    or type(item["leida"]) is not bool
                ):
                    raise ValueError("Datos de notificación inválidos")

                fecha = datetime.fromisoformat(
                    item["fechaRegistro"]
                )

                if fecha.utcoffset() != timedelta(0):
                    raise ValueError("Fecha de registro inválida")

                items.append({
                    "id": item["id"],
                    "productoId": item["productoId"],
                    "nombre": item["nombre"],
                    "stockActual": actual,
                    "stockMinimo": minimo,
                    "fechaRegistro": item["fechaRegistro"],
                    "leida": item["leida"],
                })

            items.sort(
                key=lambda item: (
                    item["stockMinimo"] == 0,
                    Fraction(
                        item["stockActual"],
                        item["stockMinimo"],
                    )
                    if item["stockMinimo"] > 0
                    else Fraction(0),
                )
            )

            return {"items": items}

        except (KeyError, TypeError, ValueError) as exc:
            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
            ) from exc


    async def marcar_notificacion_leida(
        self, notificacion_id: UUID
    ) -> dict:

        try:
            await self.notificaciones.marcar_como_leida(
                str(notificacion_id)
            )

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 401:
                raise DomainError("Acceso denegado", 401) from exc

            if exc.response.status_code == 404:
                raise DomainError(
                    "Notificación no encontrada",
                    404,
                ) from exc

            if exc.response.status_code == 422:
                raise DomainError(
                    "Los datos enviados no cumplen las reglas establecidas",
                    422,
                ) from exc

            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
            ) from exc

        except Exception as exc:
            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
            ) from exc

        return {
            "mensaje": "Notificación marcada como leída"
        }

    async def _obtener_datos_desde_notificacion(
        self, notificacion_id: UUID
    ) -> dict:
        try:
            notificacion = await self.notificaciones.obtener_estado(
                str(notificacion_id)
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                try:
                    error = exc.response.json()
                except ValueError:
                    error = None
                if (
                    isinstance(error, dict)
                    and error.get("mensaje") == "Notificación no encontrada"
                ):
                    raise DomainError("Notificación no encontrada", 404) from exc
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc

        if not isinstance(notificacion, dict):
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503)

        try:
            respuesta_id = UUID(str(notificacion.get("id")))
        except (ValueError, TypeError, AttributeError) as exc:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc
        if respuesta_id != notificacion_id:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503)

        if notificacion.get("tipo") != "STOCK_BAJO_PRODUCTO":
            raise DomainError(
                "La notificación no corresponde a una alerta de bajo stock de producto",
                422,
            )

        datos = notificacion.get("datos")

        if not isinstance(datos, dict):
            datos = {}

        try:
            datos_orden = validar_datos_registro(
                tipo=datos.get("tipoProducto"),
                referencia=datos.get("referenciaProducto"),
                cantidad=datos.get("cantidad"),
                especificaciones=datos.get("especificaciones"),
            )

        except DomainError as exc:
            raise DomainError(
                MSG_DATOS_NOTIFICACION_INVALIDOS,
                422,
                {
                    "motivo": exc.message,
                    "datosDisponibles": sorted(datos),
                    "datosRequeridos": [
                        "tipo de producto",
                        "referencia de Materiales",
                        "cantidad a fabricar",
                        "especificaciones técnicas",
                    ],
                    **exc.extra,
                },
            ) from exc

        return {
            "referencia": datos_orden.referencia_material,
            "tipo_producto": datos_orden.tipo_producto,
            "cantidad": datos_orden.cantidad,
            "especificaciones": datos_orden.especificaciones,
            "insumos_terceros": datos_orden.insumos_terceros,
            "observaciones": datos_orden.observaciones,
        }

    async def registrar_desde_notificacion(
        self, notificacion_id: UUID
    ) -> Fabricacion:
        datos_orden = await self._obtener_datos_desde_notificacion(
            notificacion_id
        )

        referencia = datos_orden["referencia"]

        await self._validar_material_y_formula_notificacion(
            referencia
        )

        orden_existente = self.repo.buscar_orden_que_cubre_demanda(
        referencia,
        datos_orden["cantidad"],
        )

        if orden_existente is not None:
            raise DomainError(
                "Ya existe una orden en curso que cubre la demanda de este producto",
                409,
                {
                    "ordenId": orden_existente.id,
                    "notificacionId": str(notificacion_id),
                    "puedeMarcarComoAtendida": True,
                },
            )

        entity = Fabricacion(
        referencia_material=referencia,
        tipo_producto=datos_orden["tipo_producto"],
        cantidad=datos_orden["cantidad"],
        especificaciones=datos_orden["especificaciones"],
        insumos_terceros=datos_orden["insumos_terceros"],
        observaciones=datos_orden["observaciones"],
        )

        registrada = self.repo.save(entity)

        try:
            await self.notificaciones.marcar_como_leida(
                str(notificacion_id)
            )
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
                {
                    "ordenId": registrada.id,
                    "ordenRegistrada": True,
                    "notificacionAtendida": False,
                },
            ) from exc

        return registrada


    async def marcar_notificacion_atendida(
        self, notificacion_id: UUID
    ) -> dict:
        datos_orden = await self._obtener_datos_desde_notificacion(
            notificacion_id
        )

        orden_existente = self.repo.buscar_orden_que_cubre_demanda(
            datos_orden["referencia"],
            datos_orden["cantidad"],
        )

        if orden_existente is None:
            raise DomainError(
                "No existe una orden en curso que cubra la demanda de este producto",
                409,
            )

        try:
            await self.notificaciones.marcar_como_leida(
                str(notificacion_id)
            )

        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            raise DomainError(
                MSG_NOTIFICACIONES_NO_DISPONIBLE,
                503,
            ) from exc

        return {
            "mensaje": "Notificación marcada como atendida correctamente",
            "notificacionId": str(notificacion_id),
            "ordenId": orden_existente.id,
            "notificacionAtendida": True,
        }

    async def _validar_material_y_formula_notificacion(
        self, referencia: str
    ) -> None:
        if settings.external_mode == "mock":
            try:
                await self._consultar_material(referencia)
            except DomainError as exc:
                if exc.status_code == 422:
                    raise DomainError(
                        MSG_DATOS_NOTIFICACION_INVALIDOS,
                        422,
                        {
                            "campo": "referenciaProducto",
                            "motivo": exc.message,
                        },
                    ) from exc
                raise

        try:
            formula = await self._consultar_formula(referencia)

        except DomainError as exc:
            if exc.status_code in (404, 409, 422):
                raise DomainError(
                    MSG_DATOS_NOTIFICACION_INVALIDOS,
                    422,
                    {
                        "campo": "formula",
                        "motivo": exc.message,
                    },
                ) from exc
            raise

        if not isinstance(formula, dict):
            raise DomainError(
                MSG_DATOS_NOTIFICACION_INVALIDOS,
                422,
                {
                    "campo": "formula",
                    "motivo": "No se obtuvo una fórmula válida",
                },
            )

        try:
            validar_formula_aprobada(formula.get("estado"))

        except DomainError as exc:
            raise DomainError(
                MSG_DATOS_NOTIFICACION_INVALIDOS,
                422,
                {
                    "campo": "formula",
                    "motivo": exc.message,
                },
            ) from exc
        

    async def registrar(
        self,
        data: FabricacionCreate,
        fabricante_id: str | None = None,
        desde_notificacion: bool = False,
    ) -> Fabricacion:
        datos = validar_datos_registro(
            data.tipo_producto,
            data.referencia_material,
            data.cantidad,
            data.especificaciones,
            data.insumos_terceros,
            data.observaciones,
            exigir_especificaciones=not desde_notificacion,
        )
        if settings.external_mode == "mock":
            await self._consultar_material(datos.referencia_material)
        try:
            formula = await self._consultar_formula(datos.referencia_material)
        except DomainError as exc:
            if exc.status_code == 404:
                raise DomainError(MSG_REFERENCIA_INVALIDA, 422) from exc
            raise
        if not isinstance(formula, dict):
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503)
        validar_formula_aprobada(formula.get("estado"))

        entity = Fabricacion(
            referencia_material=datos.referencia_material,
            tipo_producto=datos.tipo_producto,
            cantidad=datos.cantidad,
            observaciones=datos.observaciones,
            especificaciones=datos.especificaciones,
            insumos_terceros=datos.insumos_terceros,
            fabricante_id=fabricante_id,
        )
        return self.repo.save(entity)

    async def _consultar_material(self, referencia: str) -> dict:
        try:
            material = await self.materiales.obtener_material(referencia)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise DomainError(MSG_REFERENCIA_INVALIDA, 422) from exc
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc
        if (
            not isinstance(material, dict)
            or not isinstance(material.get("id"), str)
            or not material["id"].strip()
        ):
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503)
        return material

    async def validar(
        self, fabricacion_id: str
        ) -> tuple[Fabricacion, list[dict]]:

        entity = self.repo.get(fabricacion_id)

        if entity is None:
            raise DomainError("No se encontró la orden", 404)

        if entity.estado != EstadoFabricacion.REGISTRADA:
            raise DomainError(
                "Solo se pueden validar órdenes en estado Registrada",
                409,
            )

        terceros = self._insumos_terceros(entity)
        formula = await self.formula(fabricacion_id)

        faltantes = []
        requerimientos: dict[tuple[str, str], Decimal] = {}

        for insumo in formula["insumos"]:
            codigo = insumo["codigoMaterial"]
            unidad = insumo["unidadMedida"]

            requerido = (
                Decimal(str(insumo["cantidadPorUnidad"]))
                * entity.cantidad
            )

            clave = (codigo, unidad)

            total = requerimientos.get(clave, Decimal(0)) + requerido

            if not math.isfinite(float(total)):
                raise DomainError(
                    "La cantidad requerida de material excede el límite permitido",
                    409,
                )

            requerimientos[clave] = total

        requerimientos_tipados = {
            (codigo, unidad, MATERIA_PRIMA): cantidad
            for (codigo, unidad), cantidad in requerimientos.items()
        }
        for codigo, cantidad in terceros:
            clave_tercero = (codigo, "und", TERCERO)
            requerimientos_tipados[clave_tercero] = (
                requerimientos_tipados.get(clave_tercero, Decimal(0)) + cantidad
            )

        for (codigo, unidad, tipo), requerido in requerimientos_tipados.items():

            try:
                stock = await self._consultar_articulo(codigo, tipo, unidad)

                disponible = stock.get("disponible")

                if (
                    isinstance(disponible, bool)
                    or not isinstance(disponible, (int, float, Decimal))
                    or disponible < 0
                    or (
                        isinstance(disponible, float)
                        and not math.isfinite(disponible)
                    )
                    or (
                        tipo == MATERIA_PRIMA
                        and stock.get("unidadMedida") is not None
                        and stock.get("unidadMedida") != unidad
                    )
                ):
                    raise ValueError("Existencias o unidad inválidas")

            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    raise DomainError(
                        f"El insumo {codigo} no existe en Inventario",
                        409,
                    ) from exc
                raise DomainError(
                    "El módulo de Inventario no está disponible por el momento",
                    503,
                ) from exc
            except (httpx.HTTPError, TypeError, ValueError, AttributeError) as exc:
                raise DomainError(
                    "El módulo de Inventario no está disponible por el momento",
                    503,
                ) from exc

            disponible_decimal = Decimal(str(disponible))

            if disponible_decimal < requerido:
                faltantes.append({
                    "codigoMaterial": codigo,
                    "requerido": float(requerido),
                    "disponible": float(disponible_decimal),
                    "faltante": float(requerido - disponible_decimal),
                })

        if faltantes:
            return entity, faltantes

        entity.validar()

        return self.repo.save(entity), []

    def modificar(
        self,
        fabricacion_id: str,
        data: FabricacionUpdate,
    ) -> Fabricacion:
        entity = self._get(fabricacion_id)

        if entity.estado not in (
            EstadoFabricacion.REGISTRADA,
            EstadoFabricacion.VALIDADA,
        ):
            raise DomainError(
                "Solo se pueden modificar órdenes Registradas o Validadas",
                409,
            )

        cambios = data.model_dump(exclude_unset=True)
        if not cambios:
            raise DomainError("Debe enviar al menos un campo modificable", 422)

        requiere_revalidacion = any(
            campo in cambios
            and getattr(entity, campo) != cambios[campo]
            for campo in (
                "cantidad",
                "especificaciones",
                "especificaciones_tecnicas",
                "insumos_terceros",
            )
        )

        for campo, valor in cambios.items():
            setattr(entity, campo, valor)

        if (
            entity.estado == EstadoFabricacion.VALIDADA
            and requiere_revalidacion
        ):
            entity.estado = EstadoFabricacion.REGISTRADA

        return self.repo.save(entity)

    async def iniciar(
        self, fabricacion_id: str, usuario: dict[str, object]
    ) -> Fabricacion:
        entity = self._get(fabricacion_id)

        rol = usuario.get("role")
        if rol == "FABRICANTE":
            usuario_id = usuario.get("sub")
            if (
                not isinstance(usuario_id, str)
                or usuario_id != entity.fabricante_id
            ):
                raise DomainError(
                    "Solo el fabricante asignado puede iniciar esta orden",
                    403,
                )
        elif rol != "GERENTE_FABRICACION":
            raise DomainError(
                "No tiene autorización para iniciar esta orden",
                403,
            )

        if entity.estado != EstadoFabricacion.VALIDADA:
            raise DomainError(
                "Solo se pueden iniciar órdenes Validadas",
                409,
            )

        formula = await self._consultar_formula(entity.referencia_material)
        if settings.external_mode != "mock":
            self._insumos_formula(formula)
        entity.iniciar(formula)
        return self.repo.save(entity)

    async def formula(self, fabricacion_id: str) -> dict:
        entity = self._get(fabricacion_id)
        formula = await self._consultar_formula(entity.referencia_material)
        return {
            "referenciaProducto": entity.referencia_material,
            "insumos": self._insumos_formula(formula),
        }

    async def _consultar_formula(self, referencia: str) -> dict:
        formula_id = referencia
        if settings.external_mode != "mock":
            formula_id = await self._resolver_formula_id(referencia)

        try:
            formula = await self.materiales.obtener_formula(formula_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise DomainError("No existe una fórmula para esa referencia", 404) from exc
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc

        if settings.external_mode == "mock":
            return formula

        if formula.get("formulaId") != formula_id or (
            not settings.materiales_formula_por_referencia.get(referencia)
            and not self._nombre_coincide(formula, referencia)
        ):
            raise DomainError("No se pudo confirmar la fórmula de la referencia", 409)

        estado = formula.get("estado")
        version = formula.get("version")
        if (
            estado not in tuple(EstadoFormula)
            or type(version) is not int
            or version < 1
        ):
            raise DomainError("La fórmula está incompleta", 409)

        componentes = formula.get("componentes")
        if not isinstance(componentes, list):
            raise DomainError("La fórmula está incompleta", 409)
        items = []
        for componente in componentes:
            if not isinstance(componente, dict):
                raise DomainError("La fórmula está incompleta", 409)
            items.append({
                "codigo": componente.get("sku"),
                "descripcion": componente.get("nombre"),
                "cantidad": componente.get("cantidad"),
                "unidad": componente.get("unidadMedida"),
            })
        return {**formula, "items": items}

    @staticmethod
    def _insumos_formula(formula: dict) -> list[dict]:
        if not formula:
            raise DomainError(
                "No existe una fórmula para esa referencia", 404
            )

        if not isinstance(formula, dict):
            raise DomainError("La fórmula está incompleta", 409)

        items = formula.get("items")

        if not isinstance(items, list) or not items:
            raise DomainError("La fórmula está incompleta", 409)

        campos_texto = ["codigo", "descripcion", "unidad"]
        insumos = []

        for insumo in items:

            if not isinstance(insumo, dict):
                raise DomainError("La fórmula está incompleta", 409)

            for campo in campos_texto:
                valor = insumo.get(campo)

                if not isinstance(valor, str) or not valor.strip():
                    raise DomainError("La fórmula está incompleta", 409)

            cantidad = insumo.get("cantidad")

            if (
                isinstance(cantidad, bool)
                or not isinstance(cantidad, (int, float))
                or cantidad <= 0
                or (
                    isinstance(cantidad, float)
                    and not math.isfinite(cantidad)
                )
            ):
                raise DomainError("La fórmula está incompleta", 409)

            insumos.append({
                "codigoMaterial": insumo["codigo"],
                "descripcion": insumo["descripcion"],
                "cantidadPorUnidad": cantidad,
                "unidadMedida": insumo["unidad"]
            })

        return insumos

    async def cerrar(self, fabricacion_id: str, data: FabricacionCierre | None = None) -> Fabricacion:
        entity = self._get_orden(fabricacion_id)
        entity.asegurar_en_proceso()
        if entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO:
            raise DomainError("El cierre anterior requiere conciliación con Inventario", 409)
        data = data or FabricacionCierre()
        datos = validar_datos_cierre(data.cantidad_producida, data.fecha_cierre, entity.cantidad, _hoy())

        referencia = entity.id
        if len(referencia) > 30:
            referencia = "FAB-" + urlsafe_b64encode(UUID(entity.id).bytes).decode().rstrip("=")
        entity.cerrar(datos.cantidad_producida, datos.fecha_cierre)
        entity.referencia_fabricacion = referencia
        entity.marcar_no_sincronizada()
        await self._sincronizar_movimientos(entity, nuevo=True)
        return entity

    async def sincronizar(self, fabricacion_id: str) -> Fabricacion:
        entity = self._get(fabricacion_id)
        entity.preparar_reintento_sincronizacion()
        if not entity.fecha_cierre or not entity.referencia_fabricacion:
            raise DomainError("El cierre anterior requiere conciliación con Inventario", 503)
        await self._sincronizar_movimientos(entity)
        if entity.sincronizacion != EstadoSincronizacion.SINCRONIZADO:
            raise DomainError("El módulo de Inventario no está disponible por el momento", 503)
        return entity

    def _get_orden(self, fabricacion_id: str) -> Fabricacion:
        entity = self.repo.get(fabricacion_id)
        if entity is None:
            raise DomainError(MSG_ORDEN_NO_ENCONTRADA, 404)
        return entity

    async def _sincronizar_movimientos(self, entity: Fabricacion, *, nuevo: bool = False) -> None:
        fecha = entity.fecha_cierre
        referencia = entity.referencia_fabricacion
        cantidad = entity.cantidad_producida
        if fecha is None or referencia is None or cantidad is None:
            raise ValueError("Faltan los datos del cierre")

        ingreso = entity.ingreso_inventario or {"estado": "pendiente"}
        salida = entity.salida_inventario or {"estado": "pendiente"}
        if not nuevo and (
            "incierto" in (ingreso["estado"], salida["estado"])
            or ingreso.get("modo", settings.external_mode) != settings.external_mode
        ):
            return

        self.repo.save_cierre(entity)
        try:
            if "codigo" not in ingreso:
                codigo, lineas = await self._preparar_movimientos(entity, cantidad)
                ingreso = {
                    "estado": "pendiente", "codigo": codigo, "modo": settings.external_mode,
                }
                salida = {"estado": "pendiente", "lineas": lineas}
                entity.salida_inventario = salida
        except (DomainError, httpx.HTTPError, ValueError, TypeError):
            # Aun no se envio ningun movimiento. Se puede corregir la configuracion
            # o el catalogo y volver a preparar el cierre.
            return

        if ingreso["estado"] != "confirmado":
            entity.ingreso_inventario = {**ingreso, "estado": "incierto"}
            self.repo.save_cierre(entity)
            try:
                confirmado = await self.inventario.ingresar(
                    referencia, fecha, ingreso["codigo"], cantidad
                )
            except (httpx.ConnectError, httpx.ConnectTimeout):
                confirmado = False
            except (httpx.HTTPError, ValueError, TypeError):
                return
            entity.ingreso_inventario = {
                **ingreso, "estado": "confirmado" if confirmado else "pendiente",
            }
            entity.inventario_ingreso_confirmado = confirmado
            self.repo.save_cierre(entity)
            if not confirmado:
                return

        pendientes = salida["lineas"]
        while pendientes:
            lote, siguientes = pendientes[:MAX_LINEAS_SALIDA], pendientes[MAX_LINEAS_SALIDA:]
            entity.salida_inventario = {**salida, "lineas": pendientes, "estado": "incierto"}
            self.repo.save_cierre(entity)
            try:
                rechazadas, detalles = await self.inventario.descontar(referencia, fecha, lote)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                rechazadas, detalles = lote, []
            except (httpx.HTTPError, ValueError, TypeError):
                return
            pendientes = rechazadas + siguientes
            salida = {
                "estado": "pendiente" if pendientes else "confirmado",
                "lineas": pendientes,
                "lineasRechazadas": detalles,
                "confirmadas": [
                    *salida.get("confirmadas", []),
                    *(linea for linea in lote if linea not in rechazadas),
                ],
            }
            entity.salida_inventario = salida
            entity.inventario_salida_pendiente = pendientes
            if not pendientes:
                entity.marcar_sincronizada()
            self.repo.save_cierre(entity)
            if rechazadas:
                return

    async def _preparar_movimientos(
        self, entity: Fabricacion, cantidad_producida: int,
    ) -> tuple[str, list[dict[str, str]]]:
        codigo_producto = settings.inventario_producto_por_referencia.get(
            entity.referencia_material, entity.referencia_material
        )
        await self._consultar_articulo(codigo_producto, PRODUCTO_TERMINADO)
        cantidades: dict[str, Decimal] = {}
        tipos_unidades: dict[str, tuple[str, str]] = {}
        formula = entity.formula_snapshot or {}
        for item in self._insumos_formula(formula):
            codigo = item["codigoMaterial"]
            unidad = item["unidadMedida"]
            if tipos_unidades.setdefault(codigo, (MATERIA_PRIMA, unidad)) != (MATERIA_PRIMA, unidad):
                raise ValueError("Un componente tiene unidades incompatibles")
            cantidad = Decimal(str(item["cantidadPorUnidad"])) * cantidad_producida
            cantidades[codigo] = cantidades.get(codigo, Decimal(0)) + cantidad
        for codigo, cantidad_tercero in self._insumos_terceros(entity):
            if tipos_unidades.setdefault(codigo, (TERCERO, "und")) != (TERCERO, "und"):
                raise ValueError("Un código aparece como materia prima y artículo de terceros")
            cantidades[codigo] = cantidades.get(codigo, Decimal(0)) + cantidad_tercero

        if not cantidades:
            raise ValueError("La salida debe tener al menos una línea")
        lineas = []
        for codigo, total in cantidades.items():
            tipo, unidad = tipos_unidades[codigo]
            await self._consultar_articulo(codigo, tipo, unidad)
            cantidad_texto = format(total, "f")
            entero, _, fraccion = cantidad_texto.partition(".")
            fraccion = fraccion.rstrip("0")
            if len(fraccion) > (0 if unidad == "und" else 2):
                raise ValueError("La cantidad no respeta la precisión de Inventario")
            lineas.append({
                "codigo": codigo,
                "cantidad": f"{entero}.{fraccion}" if fraccion else entero,
            })
        return codigo_producto, lineas

    @staticmethod
    def _insumos_terceros(entity: Fabricacion) -> list[tuple[str, int]]:
        resultado = []
        for insumo in entity.insumos_terceros or []:
            tipo, cantidad = insumo.get("tipo"), insumo.get("cantidad")
            if not isinstance(tipo, str) or type(cantidad) is not int or cantidad <= 0:
                raise DomainError("Los insumos de terceros no son válidos", 409)
            codigo = settings.inventario_tercero_por_tipo.get(tipo)
            if not codigo and re.fullmatch(r"AT-[0-9]{5}", tipo):
                codigo = tipo
            if not codigo:
                raise DomainError(
                    "No se pueden validar insumos de terceros sin su código de artículo en Inventario", 409
                )
            resultado.append((codigo, cantidad))
        return resultado

    async def _consultar_articulo(
        self, codigo: str, tipo: str, unidad: str | None = None,
    ) -> dict:
        if not codigo.strip():
            raise ValueError("Falta el código del artículo")
        ficha = await self.inventario.consultar_disponibilidad(codigo)
        if settings.external_mode != "mock" and (
            ficha.get("tipo") != tipo
            or (tipo == MATERIA_PRIMA and ficha.get("unidadMedida") != unidad)
        ):
            raise ValueError("El tipo o la unidad del artículo no coincide con Inventario")
        return ficha

    def obtener(self, fabricacion_id: str) -> Fabricacion:
        return self._get(fabricacion_id)

    def listar(self, page: int, estado: str | None) -> list[Fabricacion]:
        return self.repo.list((page - 1) * 20, 20, estado)

    def _get(self, fabricacion_id: str) -> Fabricacion:
        entity = self.repo.get(fabricacion_id)
        if entity is None:
            raise DomainError("Fabricación no encontrada", 404)
        return entity

    async def _resolver_formula_id(self, referencia: str) -> str:
        if len(referencia) > 80 or re.fullmatch(r"mat-[0-9]{3,}", referencia, flags=re.IGNORECASE):
            raise DomainError("No existe una fórmula para esa referencia", 404)

        formula_confirmada = settings.materiales_formula_por_referencia.get(referencia)
        try:
            formulas = await self.materiales.buscar_formulas(referencia)
        except httpx.HTTPStatusError as exc:
            if formula_confirmada and exc.response.status_code == 400:
                return formula_confirmada
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503) from exc

        if formula_confirmada:
            return formula_confirmada

        if not formulas:
            raise DomainError("No existe una fórmula para esa referencia", 404)

        coincidencias = [
            formula for formula in formulas if self._nombre_coincide(formula, referencia)
        ]
        if not settings.materiales_nombre_formula_es_referencia or len(coincidencias) != 1:
            raise DomainError("No se pudo confirmar una fórmula única para la referencia", 409)

        formula_id = coincidencias[0].get("formulaId")
        if not isinstance(formula_id, str) or not formula_id.strip():
            raise DomainError(MSG_MATERIALES_NO_DISPONIBLE, 503)
        return formula_id

    @staticmethod
    def _nombre_coincide(formula: dict, referencia: str) -> bool:
        nombre = formula.get("nombre")
        return isinstance(nombre, str) and nombre.strip().casefold() == referencia.casefold()
