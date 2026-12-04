import math
import re
from base64 import urlsafe_b64encode
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from uuid import UUID

import httpx
from sqlalchemy.orm import Session

from app.application.schemas.fabricacion_schema import (
    FabricacionCierre,
    FabricacionCreate,
    FabricacionDetalle,
    FabricacionesListado,
    FabricacionRead,
    FabricacionUpdate,
    MaterialDetalle,
    MovimientosDetalle,
    OrdenListado,
)
from app.application.schemas.notificacion_schema import (
    FiltrosNotificacionesStock,
    NotificacionesStockListado,
    NotificacionStock,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, EstadoFormula, EstadoSincronizacion
from app.domain.validators import (
    MSG_CANTIDAD_INVALIDA,
    MSG_ESTADO_MODIFICACION,
    MSG_ORDEN_NO_ENCONTRADA,
    MSG_REFERENCIA_INVALIDA,
    TIPOS_INSUMOS_TERCEROS,
    DatosOrden,
    FiltrosOrdenes,
    validar_cantidad,
    validar_datos_cierre,
    validar_datos_registro,
    validar_formula_aprobada,
)
from app.infrastructure.external.inventario_client import (
    MATERIA_PRIMA,
    PRODUCTO_TERMINADO,
    TERCERO,
    UNIDADES_MATERIA_PRIMA,
    InventarioClient,
)
from app.infrastructure.external.materiales_client import MaterialesClient
from app.infrastructure.external.notificaciones_client import NotificacionesClient
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository

MAX_LINEAS_SALIDA = 50
MAX_ANTIGUEDAD_INGRESO_DIAS = 30
ZONA_BOGOTA = timezone(timedelta(hours=-5))
MSG_MODO_PRODUCCION = "El modo de producción de la orden requiere conciliación con Inventario"
MSG_FORMULA_REVALIDAR = "La fórmula requiere volver a validar la orden"
MSG_INVENTARIO_NO_DISPONIBLE = "El módulo de Inventario no está disponible por el momento"

MSG_MATERIALES_NO_DISPONIBLE = "El módulo de Materiales no está disponible por el momento"
MSG_NOTIFICACIONES_NO_DISPONIBLE = (
    "El módulo de Notificaciones no está disponible por el momento"
)
MSG_NOTIFICACION_NO_ENCONTRADA = "Notificación no encontrada"
MSG_URL_CALLBACK_INVALIDA = "La URL del callback debe ser una dirección HTTPS válida"
MSG_DATOS_NOTIFICACION_INVALIDOS = (
    "No fue posible obtener los datos de la orden desde la notificación"
)


def _hoy_inventario() -> date:
    return datetime.now(ZONA_BOGOTA).date()


def _hoy() -> date:
    return datetime.now(timezone(timedelta(hours=settings.utc_offset_hours))).date()


class FabricacionService:
    def __init__(self, db: Session):
        self.repo = FabricacionRepository(db)
        self.materiales = MaterialesClient()
        self.inventario = InventarioClient()
        self.notificaciones = NotificacionesClient()

    async def listar_notificaciones_stock(
        self, filtros: FiltrosNotificacionesStock,
    ) -> NotificacionesStockListado:
        if filtros.desde is not None and filtros.hasta is not None and filtros.desde > filtros.hasta:
            raise DomainError("La fecha de inicio no puede ser posterior a la fecha de fin", 422)

        try:
            respuesta = await self.notificaciones.listar_bajo_stock(filtros)
            alertas: dict[UUID, NotificacionStock] = {}
            for item in respuesta:
                alerta = NotificacionStock.model_validate(item.model_dump())
                alertas.setdefault(alerta.id, alerta)
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc

        for alerta in alertas.values():
            if alerta.stockMinimo == 0:
                raise DomainError(
                    MSG_NOTIFICACIONES_NO_DISPONIBLE, 503,
                    {"notificacionId": str(alerta.id), "motivo": "El stock mínimo es cero"},
                )
        return NotificacionesStockListado(items=sorted(
            alertas.values(), key=lambda alerta: Fraction(alerta.stockActual, alerta.stockMinimo),
        ))

    async def marcar_notificacion_leida(self, notificacion_id: UUID) -> None:
        """HU_CSFAB_08 (4.1): marca la notificación como leída directamente en Notificaciones."""
        try:
            encontrada = await self.notificaciones.marcar_leida(notificacion_id)
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc
        if not encontrada:
            raise DomainError(MSG_NOTIFICACION_NO_ENCONTRADA, 404)

    async def registrar_callback_notificaciones(self, url: str | None = None) -> str:
        """HU_CSFAB_08: registra en Notificaciones la URL https donde Fabricación recibe los POST."""
        destino = (url or settings.fabricacion_callback_url or "").strip()
        try:
            NotificacionesClient.validar_url_callback(destino)
        except ValueError as exc:
            raise DomainError(MSG_URL_CALLBACK_INVALIDA, 422) from exc
        try:
            await self.notificaciones.registrar_callback(destino)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 422:
                # Notificaciones exige una dirección https pública.
                raise DomainError(MSG_URL_CALLBACK_INVALIDA, 422) from exc
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc
        except RuntimeError as exc:
            # Falta configuración local (API Key o secreto del callback).
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503, {"motivo": str(exc)}) from exc
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc
        return destino

    async def _obtener_datos_desde_notificacion(self, notificacion_id: UUID) -> DatosOrden:
        try:
            notificacion = await self.notificaciones.obtener_estado(notificacion_id)
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            raise DomainError(MSG_NOTIFICACIONES_NO_DISPONIBLE, 503) from exc

        if notificacion is None:
            raise DomainError("Notificación no encontrada", 404)
        if notificacion.tipo != "STOCK_BAJO_PRODUCTO":
            raise DomainError(
                "La notificación no corresponde a una alerta de bajo stock de producto", 422
            )

        producto_id = notificacion.productoId
        if not producto_id or not producto_id.strip():
            raise DomainError(MSG_DATOS_NOTIFICACION_INVALIDOS, 422, {"campo": "productoId"})
        if not notificacion.nombre or not notificacion.nombre.strip():
            raise DomainError(MSG_DATOS_NOTIFICACION_INVALIDOS, 422, {"campo": "nombre"})
        for campo, valor in (
            ("stockActual", notificacion.stockActual), ("stockMinimo", notificacion.stockMinimo),
        ):
            if valor is None or valor < 0:
                raise DomainError(MSG_DATOS_NOTIFICACION_INVALIDOS, 422, {"campo": campo})

        if settings.external_mode == "mock" and producto_id == "PT-00001":
            # Plan de fabricacion del escenario local, independiente del stock notificado.
            return validar_datos_registro(
                tipo="Cadena", referencia="CAD-1", cantidad=8,
                especificaciones={"paso": "3/8", "calibre": "0.050"},
            )

        try:
            await self._consultar_articulo(producto_id, PRODUCTO_TERMINADO)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (400, 404):
                raise DomainError(
                    MSG_DATOS_NOTIFICACION_INVALIDOS, 422,
                    {"campo": "productoId", "motivo": "Código de producto no encontrado en Inventario"},
                ) from exc
            raise DomainError("El módulo de Inventario no está disponible por el momento", 503) from exc
        except ValueError as exc:
            raise DomainError(
                MSG_DATOS_NOTIFICACION_INVALIDOS, 422,
                {"campo": "productoId", "motivo": "No se pudo verificar el producto en Inventario"},
            ) from exc
        except (httpx.HTTPError, TypeError, RuntimeError) as exc:
            raise DomainError("El módulo de Inventario no está disponible por el momento", 503) from exc

        referencias = [
            referencia for referencia, codigo in settings.inventario_producto_por_referencia.items()
            if codigo == producto_id
        ]
        requeridos = ["tipoProducto", "cantidad", "especificaciones"]
        if len(referencias) == 1:
            await self._validar_material_y_formula_notificacion(referencias[0])
        else:
            requeridos.append("referenciaProducto")
        raise DomainError(
            MSG_DATOS_NOTIFICACION_INVALIDOS, 422,
            {"productoId": producto_id, "datosRequeridos": requeridos},
        )

    async def registrar_desde_notificacion(self, notificacion_id: UUID) -> Fabricacion:
        origen = str(notificacion_id)
        self.repo.verificar_notificacion_previa(origen)
        try:
            datos = await self._obtener_datos_desde_notificacion(notificacion_id)
            validar_cantidad(datos.cantidad)
        except DomainError as exc:
            if exc.status_code != 422 or exc.message != MSG_CANTIDAD_INVALIDA:
                raise
            raise DomainError(
                MSG_DATOS_NOTIFICACION_INVALIDOS, 422, {"campo": "cantidad", "motivo": exc.message},
            ) from exc
        referencia = datos.referencia_material
        await self._validar_material_y_formula_notificacion(referencia)

        with self.repo.bloquear_demanda(referencia):
            self.repo.verificar_notificacion_no_registrada(origen)
            orden_existente = self.repo.buscar_orden_que_cubre_demanda(referencia, datos.cantidad)
            if orden_existente is not None:
                raise DomainError(
                    "Ya existe una orden en curso que cubre la demanda de este producto", 409,
                    {
                        "ordenId": orden_existente.id,
                        "notificacionId": str(notificacion_id),
                        "puedeMarcarComoAtendida": False,
                    },
                )

            return self.repo.save(Fabricacion(
                referencia_material=referencia,
                notificacion_origen_id=origen,
                tipo_producto=datos.tipo_producto,
                cantidad=datos.cantidad,
                especificaciones=datos.especificaciones,
                insumos_terceros=datos.insumos_terceros,
                observaciones=datos.observaciones,
            ))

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
            self._insumos_formula(formula)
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
        with self.repo.bloquear_demanda(entity.referencia_material):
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

        entity = self._capturar_orden(fabricacion_id)

        if entity is None:
            raise DomainError("No se encontró la orden", 404)

        if entity.estado != EstadoFabricacion.REGISTRADA:
            raise DomainError(
                "Solo se pueden validar órdenes en estado Registrada",
                409,
            )

        terceros = self._insumos_terceros(entity)
        formula = await self._consultar_formula(entity.referencia_material)

        faltantes = []
        for codigo, (unidad, tipo, requerido) in self._requerimientos_insumos(
            formula, entity.cantidad, terceros,
        ).items():
            disponible_decimal = await self._disponibilidad_insumo(codigo, tipo, unidad)
            if disponible_decimal < requerido:
                faltantes.append({
                    "codigoMaterial": codigo,
                    "requerido": float(requerido),
                    "disponible": float(disponible_decimal),
                    "faltante": float(requerido - disponible_decimal),
                })

        if faltantes:
            self.repo.verificar_revision(entity)
            return entity, faltantes

        formula_actual = await self._consultar_formula(entity.referencia_material)
        if (
            formula_actual.get("estado") != formula.get("estado")
            or self._huella_formula(formula_actual) != self._huella_formula(formula)
        ):
            raise DomainError(MSG_FORMULA_REVALIDAR, 409)

        entity.validar(formula_actual)
        entity.modo_produccion = settings.external_mode
        return self.repo.save(entity), []

    def _requerimientos_insumos(
        self, formula: dict, unidades: int, terceros: list[tuple[str, int]],
    ) -> dict[str, tuple[str, str, Decimal]]:
        insumos = [
            (
                item["codigoMaterial"], item["unidadMedida"], MATERIA_PRIMA,
                Decimal(str(item["cantidadPorUnidad"])) * unidades,
            )
            for item in self._insumos_formula(formula)
        ]
        insumos.extend((codigo, "und", TERCERO, Decimal(cantidad)) for codigo, cantidad in terceros)
        requerimientos: dict[str, tuple[str, str, Decimal]] = {}
        for codigo, unidad, tipo, cantidad in insumos:
            unidad_previa, tipo_previo, total = requerimientos.get(codigo, (unidad, tipo, Decimal(0)))
            if (unidad_previa, tipo_previo) != (unidad, tipo):
                raise DomainError(f"El insumo {codigo} tiene unidades o tipos incompatibles", 409)
            total += cantidad
            if not math.isfinite(float(total)):
                raise DomainError("La cantidad requerida de material excede el límite permitido", 409)
            requerimientos[codigo] = (unidad, tipo, total)

        for codigo, (unidad, _, total) in requerimientos.items():
            if unidad == "und" and total != total.to_integral_value():
                raise DomainError(f"La cantidad requerida del insumo {codigo} debe ser entera", 409)
        return requerimientos

    async def _disponibilidad_insumo(self, codigo: str, tipo: str, unidad: str) -> Decimal:
        try:
            ficha = await self.inventario.consultar_disponibilidad(codigo)
            disponible = Decimal(str(ficha.get("disponible")))
            if not disponible.is_finite() or disponible < 0 or not math.isfinite(float(disponible)):
                raise ValueError("Existencias inválidas")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise DomainError(f"El insumo {codigo} no existe en Inventario", 409) from exc
            raise DomainError(MSG_INVENTARIO_NO_DISPONIBLE, 503) from exc
        except (httpx.HTTPError, TypeError, ValueError, AttributeError, InvalidOperation) as exc:
            raise DomainError(MSG_INVENTARIO_NO_DISPONIBLE, 503) from exc

        tipo_catalogo = ficha.get("tipo")
        if settings.external_mode != "mock" and tipo_catalogo != tipo:
            raise DomainError(f"El tipo del insumo {codigo} no coincide con Inventario", 409)
        unidad_catalogo = ficha.get("unidadMedida")
        if tipo == MATERIA_PRIMA and unidad_catalogo != unidad and (
            settings.external_mode != "mock" or unidad_catalogo is not None
        ):
            raise DomainError(f"La unidad del insumo {codigo} no coincide con Inventario", 409)
        return disponible

    def modificar(
        self,
        fabricacion_id: str,
        data: FabricacionUpdate,
    ) -> Fabricacion:
        entity = self._capturar_orden(fabricacion_id)
        if entity is None:
            raise DomainError(MSG_ORDEN_NO_ENCONTRADA, 404)

        if entity.estado not in (EstadoFabricacion.REGISTRADA, EstadoFabricacion.VALIDADA):
            raise DomainError(MSG_ESTADO_MODIFICACION, 409)

        cambios = data.model_dump(exclude_unset=True)
        cambia_cantidad = "cantidad" in cambios and cambios["cantidad"] != entity.cantidad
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
            entity.invalidar_validacion()

        if cambia_cantidad:
            with self.repo.bloquear_demanda(entity.referencia_material):
                return self.repo.save(entity)
        return self.repo.save(entity)

    async def iniciar(
        self, fabricacion_id: str, usuario: dict[str, object]
    ) -> Fabricacion:
        entity = self._capturar_orden(fabricacion_id)
        if entity is None:
            raise DomainError("Fabricación no encontrada", 404)

        rol = usuario.get("role")
        if rol != "GERENTE_FABRICACION" and (
            rol != "FABRICANTE"
            or not isinstance(usuario.get("sub"), str)
            or usuario["sub"] != entity.fabricante_id
        ):
            raise DomainError("No tiene autorización para realizar esta operación", 403)

        entity.asegurar_orden_validada()

        formula = await self._consultar_formula(entity.referencia_material)
        entity.asegurar_formula_iniciable(formula)
        huella_actual = self._huella_formula(formula)
        huella_validada = None
        if entity.formula_snapshot is not None:
            try:
                huella_validada = self._huella_formula(entity.formula_snapshot)
            except DomainError:
                # Una captura anterior incompleta no acredita disponibilidad.
                pass
        if huella_validada != huella_actual or not self._modo_produccion_compatible(entity):
            entity.invalidar_validacion()
            self.repo.save(entity)
            raise DomainError(MSG_FORMULA_REVALIDAR, 409)
        entity.iniciar(formula)
        entity.modo_produccion = settings.external_mode
        return self.repo.save(entity)

    def _huella_formula(self, formula: dict) -> tuple:
        componentes = sorted(
            (insumo["codigoMaterial"], insumo["unidadMedida"], insumo["cantidadPorUnidad"])
            for insumo in self._insumos_formula(formula)
        )
        return formula.get("formulaId"), formula.get("version"), componentes

    async def formula(self, fabricacion_id: str) -> dict:
        entity = self._capturar_orden(fabricacion_id)
        if entity is None:
            raise DomainError("Fabricación no encontrada", 404)
        formula = await self._consultar_formula(entity.referencia_material)
        return {
            "referenciaProducto": entity.referencia_material,
            "insumos": self._insumos_formula(formula),
        }

    def _capturar_orden(self, fabricacion_id: str) -> Fabricacion | None:
        # El repositorio materializa una entidad de dominio sin carga diferida.
        try:
            return self.repo.get(fabricacion_id)
        finally:
            self.repo.finalizar_lectura()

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
        ):
            raise DomainError("La fórmula está incompleta", 409)

        componentes = formula.get("componentes")
        if not isinstance(componentes, list):
            raise DomainError("La fórmula está incompleta", 409)
        items = []
        for componente in componentes:
            unidad = componente.get("unidadMedida") if isinstance(componente, dict) else None
            if not isinstance(unidad, str) or unidad not in UNIDADES_MATERIA_PRIMA:
                raise DomainError("La fórmula está incompleta", 409)
            items.append({
                "codigo": componente.get("sku"),
                "descripcion": componente.get("nombre"),
                "cantidad": componente.get("cantidad"),
                "unidad": unidad,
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
        if not self._modo_produccion_compatible(entity):
            raise DomainError(MSG_MODO_PRODUCCION, 409)
        entity.cerrar(datos.cantidad_producida, datos.fecha_cierre)
        entity.referencia_fabricacion = referencia
        entity.marcar_no_sincronizada()
        entity.ingreso_inventario = {"estado": "pendiente", "modo": settings.external_mode}
        entity.salida_inventario = {"estado": "pendiente"}
        await self._sincronizar_movimientos(entity)
        return entity

    async def sincronizar(self, fabricacion_id: str) -> Fabricacion:
        entity = self._get(fabricacion_id)
        entity.preparar_reintento_sincronizacion()
        ingreso, salida = entity.ingreso_inventario, entity.salida_inventario
        if (
            entity.fecha_cierre is None or not entity.referencia_fabricacion
            or entity.cantidad_producida is None or not ingreso or not salida
        ):
            raise DomainError(
                MSG_INVENTARIO_NO_DISPONIBLE, 503,
                {"motivo": "El cierre anterior requiere conciliación con Inventario"},
            )
        if (
            not self._modo_produccion_compatible(entity)
            or ingreso.get("modo") != settings.external_mode
            or ingreso.get("estado") not in ("pendiente", "rechazado", "confirmado")
            or salida.get("estado") not in ("pendiente", "rechazado", "confirmado")
            or ("codigo" in ingreso) != isinstance(salida.get("lineas"), list)
            or ("codigo" not in ingreso and (
                ingreso.get("estado") != "pendiente" or salida.get("estado") != "pendiente"
                or entity.inventario_salida_pendiente is not None
            ))
            or (ingreso.get("estado") == "confirmado") != entity.inventario_ingreso_confirmado
        ):
            raise DomainError(
                MSG_INVENTARIO_NO_DISPONIBLE, 503,
                {"motivo": "Los movimientos requieren conciliación con Inventario"},
            )
        await self._sincronizar_movimientos(entity)
        if entity.sincronizacion != EstadoSincronizacion.SINCRONIZADO:
            raise DomainError(MSG_INVENTARIO_NO_DISPONIBLE, 503)
        return entity

    @staticmethod
    def _modo_produccion_compatible(entity: Fabricacion) -> bool:
        return entity.modo_produccion == settings.external_mode or (
            entity.modo_produccion is None and settings.external_mode == "mock"
        )

    def _get_orden(self, fabricacion_id: str) -> Fabricacion:
        entity = self.repo.get(fabricacion_id)
        if entity is None:
            raise DomainError(MSG_ORDEN_NO_ENCONTRADA, 404)
        return entity

    @staticmethod
    def _evidencia_movimiento(
        movimiento: dict, estado: str, evidencia: dict, *, nuevo: bool = False,
    ) -> dict:
        intentos = movimiento.get("intentos", [])
        if nuevo:
            intentos = [*intentos, {
                **evidencia, "estado": estado, "reclamadoEn": datetime.now(UTC).isoformat(),
            }]
        else:
            intentos = [*intentos[:-1], {
                **intentos[-1], **evidencia, "estado": estado,
                "resueltoEn": datetime.now(UTC).isoformat(),
            }]
        return {**movimiento, "estado": estado, "intentos": intentos}

    @staticmethod
    def _evidencia_error_inventario(exc: Exception) -> dict:
        evidencia: dict[str, str | int] = {"error": type(exc).__name__}
        if isinstance(exc, httpx.HTTPStatusError):
            evidencia["codigoHttp"] = exc.response.status_code
            if exc.response.status_code == 429:
                espera = exc.response.headers.get("Retry-After", "").strip()
                if re.fullmatch(r"[0-9]+", espera):
                    evidencia["retryAfter"] = espera
        return evidencia

    async def _sincronizar_movimientos(self, entity: Fabricacion) -> None:
        fecha = entity.fecha_cierre
        referencia = entity.referencia_fabricacion
        cantidad = entity.cantidad_producida
        ingreso, salida = entity.ingreso_inventario, entity.salida_inventario
        if fecha is None or referencia is None or cantidad is None or ingreso is None or salida is None:
            raise ValueError("Faltan los datos del cierre")

        # El CAS confirma el cierre y termina la transacción antes de consultar Inventario.
        self.repo.save_cierre(entity)
        if settings.external_mode == "http" and ingreso["estado"] != "confirmado":
            antiguedad = (_hoy_inventario() - fecha).days
            if not 0 <= antiguedad <= MAX_ANTIGUEDAD_INGRESO_DIAS:
                entity.ingreso_inventario = {
                    **ingreso,
                    "preparacion": {"motivo": "La fecha queda fuera de la ventana de ingreso de Inventario"},
                }
                self.repo.save_cierre(entity)
                return
        if "codigo" not in ingreso:
            try:
                codigo, lineas = await self._preparar_movimientos(entity, cantidad)
            except (DomainError, httpx.HTTPError, ValueError, TypeError) as exc:
                entity.ingreso_inventario = {
                    **ingreso, "preparacion": self._evidencia_error_inventario(exc),
                }
                self.repo.save_cierre(entity)
                return
            ingreso = {**ingreso, "codigo": codigo}
            salida = {**salida, "lineas": lineas}
            entity.salida_inventario = salida
            entity.inventario_salida_pendiente = lineas

        if ingreso["estado"] != "confirmado":
            ingreso = self._evidencia_movimiento(
                ingreso, "incierto", {"codigo": ingreso["codigo"], "cantidad": str(cantidad)}, nuevo=True,
            )
            entity.ingreso_inventario = ingreso
            self.repo.save_cierre(entity)
            evidencia: dict = {}
            try:
                confirmado = await self.inventario.ingresar(
                    referencia, fecha, ingreso["codigo"], cantidad
                )
                estado = "confirmado" if confirmado else "rechazado"
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                estado, evidencia = "pendiente", self._evidencia_error_inventario(exc)
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                estado, evidencia = "incierto", self._evidencia_error_inventario(exc)
            entity.ingreso_inventario = self._evidencia_movimiento(ingreso, estado, evidencia)
            entity.inventario_ingreso_confirmado = estado == "confirmado"
            self.repo.save_cierre(entity)
            if not entity.inventario_ingreso_confirmado:
                return

        pendientes = salida["lineas"]
        while pendientes:
            lote, siguientes = pendientes[:MAX_LINEAS_SALIDA], pendientes[MAX_LINEAS_SALIDA:]
            salida = self._evidencia_movimiento(salida, "incierto", {"lineas": lote}, nuevo=True)
            entity.salida_inventario = salida
            self.repo.save_cierre(entity)
            try:
                rechazadas, detalles = await self.inventario.descontar(referencia, fecha, lote)
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
                entity.salida_inventario = self._evidencia_movimiento(
                    salida, "pendiente", self._evidencia_error_inventario(exc),
                )
                self.repo.save_cierre(entity)
                return
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                entity.salida_inventario = self._evidencia_movimiento(
                    salida, "incierto", self._evidencia_error_inventario(exc),
                )
                self.repo.save_cierre(entity)
                return
            pendientes = rechazadas + siguientes
            confirmadas = [linea for linea in lote if linea not in rechazadas]
            estado_lote = "rechazado" if rechazadas else "confirmado"
            salida = self._evidencia_movimiento(salida, estado_lote, {
                "confirmadas": confirmadas, "rechazadas": rechazadas, "lineasRechazadas": detalles,
            })
            salida.update(
                estado="rechazado" if rechazadas else "pendiente" if pendientes else "confirmado",
                lineas=pendientes,
                lineasRechazadas=detalles,
                confirmadas=[*salida.get("confirmadas", []), *confirmadas],
            )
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
        requerimientos = self._requerimientos_insumos(
            entity.formula_snapshot or {}, cantidad_producida, self._insumos_terceros(entity),
        )
        lineas = []
        for codigo, (unidad, tipo, total) in requerimientos.items():
            await self._consultar_articulo(codigo, tipo, unidad)
            cantidad_texto = format(total, "f")
            entero, _, fraccion = cantidad_texto.partition(".")
            fraccion = fraccion.rstrip("0")
            if len(fraccion) > 2:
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

    def detalle(self, fabricacion_id: str, tipo_insumo: str | None = None) -> FabricacionDetalle:
        if tipo_insumo and tipo_insumo not in TIPOS_INSUMOS_TERCEROS:
            raise DomainError("El tipo de insumo no es válido", 422)
        entity = self._get_orden(fabricacion_id)
        previstos = self._materiales_previstos(entity)
        ficha: dict[str, tuple[str | None, str | None]] = {}
        for material in previstos:
            datos = (material.descripcion, material.unidadMedida)
            if ficha.setdefault(material.codigoMaterial, datos) != datos:
                ficha[material.codigoMaterial] = (None, None)

        ingreso = entity.ingreso_inventario or {}
        salida = entity.salida_inventario or {}
        estado_salida = salida.get("estado")
        lineas = salida.get("lineas")
        lineas = lineas if isinstance(lineas, list) else []

        intentos_salida = salida.get("intentos")
        inciertas: list[dict] = []
        if estado_salida == "incierto":
            inciertas = intentos_salida[-1]["lineas"] if intentos_salida else lineas[:MAX_LINEAS_SALIDA]
        pendientes = (
            lineas[len(inciertas):] if estado_salida in ("pendiente", "rechazado", "incierto") else []
        )
        rechazadas = salida.get("lineasRechazadas")
        insumos = [
            insumo for insumo in entity.insumos_terceros
            if not tipo_insumo or insumo.get("tipo") == tipo_insumo
        ]
        datos_orden = FabricacionRead.model_validate(entity).model_dump()
        datos_orden["insumos_terceros"] = insumos
        return FabricacionDetalle(
            **datos_orden,
            tipoProducto=entity.tipo_producto,
            referenciaProducto=entity.referencia_material,
            fechaRegistro=entity.created_at,
            insumosTerceros=insumos,
            sincronizacionInventario=entity.sincronizacion,
            materialesPrevistos=previstos,
            materialesConsumidos=self._lineas_detalle(salida.get("confirmadas"), ficha),
            movimientosInventario=MovimientosDetalle(
                modo=ingreso.get("modo"),
                estadoIngreso=ingreso.get("estado") or (
                    "confirmado" if entity.inventario_ingreso_confirmado else None
                ),
                estadoSalida=estado_salida,
                lineasPendientes=self._lineas_detalle(pendientes, ficha),
                lineasInciertas=self._lineas_detalle(inciertas, ficha),
                lineasSinEvidencia=self._lineas_detalle(
                    entity.inventario_salida_pendiente if not salida else None, ficha
                ),
                lineasRechazadas=(
                    [mensaje for mensaje in rechazadas if isinstance(mensaje, str)]
                    if isinstance(rechazadas, list) else []
                ),
            ),
        )

    def _materiales_previstos(self, entity: Fabricacion) -> list[MaterialDetalle]:
        try:
            insumos = self._insumos_formula(entity.formula_snapshot or {})
        except DomainError:
            # Los registros historicos pueden carecer de una formula utilizable.
            return []
        cantidad = entity.cantidad_producida if entity.cantidad_producida is not None else entity.cantidad
        return [
            MaterialDetalle(
                codigoMaterial=insumo["codigoMaterial"],
                descripcion=insumo["descripcion"],
                cantidad=Decimal(str(insumo["cantidadPorUnidad"])) * cantidad,
                unidadMedida=insumo["unidadMedida"],
            )
            for insumo in insumos
        ]

    @staticmethod
    def _lineas_detalle(
        lineas: object, ficha: dict[str, tuple[str | None, str | None]],
    ) -> list[MaterialDetalle]:
        if not isinstance(lineas, list):
            return []
        materiales = []
        for linea in lineas:
            if not isinstance(linea, dict):
                continue
            codigo = linea.get("codigo")
            if not isinstance(codigo, str) or not codigo.strip():
                continue
            try:
                cantidad = Decimal(str(linea.get("cantidad")))
            except InvalidOperation:
                continue
            if not cantidad.is_finite() or cantidad <= 0:
                continue
            descripcion, unidad = ficha.get(codigo, (None, None))
            materiales.append(MaterialDetalle(
                codigoMaterial=codigo, descripcion=descripcion, cantidad=cantidad, unidadMedida=unidad,
            ))
        return materiales

    async def listar(self, pagina: int, filtros: FiltrosOrdenes) -> FabricacionesListado:
        tamano = 20
        prioridad = await self._prioridad_ordenes(filtros) if filtros.urgencia else None
        if prioridad == {}:
            return FabricacionesListado(items=[], pagina=pagina, tamano=tamano, total=0)
        items, total = self.repo.listar_resumen(filtros, (pagina - 1) * tamano, tamano, prioridad)
        return FabricacionesListado(
            items=[OrdenListado.model_validate(item) for item in items],
            pagina=pagina,
            tamano=tamano,
            total=total,
        )

    async def _prioridad_ordenes(self, filtros: FiltrosOrdenes) -> dict[str, int]:
        existencias_por_codigo: dict[str, Decimal] = {}
        existencias_por_referencia: dict[str, Decimal] = {}
        for referencia in self.repo.referencias_para_urgencia(filtros):
            codigo = settings.inventario_producto_por_referencia.get(referencia, referencia)
            if codigo not in existencias_por_codigo:
                try:
                    ficha = await self._consultar_articulo(codigo, PRODUCTO_TERMINADO)
                    existencias = Decimal(str(ficha.get("disponible")))
                    if not existencias.is_finite() or existencias < 0:
                        raise ValueError("Existencias inválidas")
                except (httpx.HTTPError, InvalidOperation, TypeError, ValueError) as exc:
                    raise DomainError(
                        "El módulo de Inventario no está disponible por el momento", 503
                    ) from exc
                existencias_por_codigo[codigo] = existencias
            existencias_por_referencia[referencia] = existencias_por_codigo[codigo]

        niveles = {
            stock: nivel
            for nivel, stock in enumerate(sorted(set(existencias_por_referencia.values())))
        }
        return {referencia: niveles[stock] for referencia, stock in existencias_por_referencia.items()}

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
