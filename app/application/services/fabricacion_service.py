import math
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.application.schemas.fabricacion_schema import (
    CierreCreate,
    FabricacionCreate,
    FabricacionUpdate,
)
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion
from app.domain.validators import (
    MSG_ORDEN_NO_ENCONTRADA,
    MSG_REFERENCIA_INVALIDA,
    validar_datos_cierre,
    validar_datos_registro,
)
from app.infrastructure.external.inventario_client import (
    InventarioClient,
    InventarioNoConfirmoError,
)
from app.infrastructure.external.materiales_client import MaterialesClient
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository

MSG_MATERIALES_NO_DISPONIBLE = "El módulo de Materiales no está disponible por el momento"
MSG_INVENTARIO_NO_DISPONIBLE = "El módulo de Inventario no está disponible por el momento"
MAX_LINEAS_SALIDA = 50  # límite de líneas por solicitud en POST /inventario/salidas/fabricacion
_ERRORES_INVENTARIO = (httpx.HTTPError, InventarioNoConfirmoError)


def _numero(valor: Decimal) -> int | float:
    return int(valor) if valor == valor.to_integral_value() else float(valor)


def _lineas_rechazadas(lote: list[dict[str, Any]], rechazadas: list[str]) -> list[dict[str, Any]]:
    """Líneas del lote que Inventario rechazó (identificadas por su código en el mensaje).

    Si los mensajes no mencionan ningún código se conserva todo el lote como pendiente.
    """
    texto = " ".join(rechazadas)
    return [linea for linea in lote if linea["codigo"] in texto] or lote


def _hoy() -> date:
    """Fecha actual de negocio (UTC-5 por defecto, sin horario de verano)."""
    zona = timezone(timedelta(hours=settings.utc_offset_hours))
    return datetime.now(UTC).astimezone(zona).date()


class FabricacionService:
    def __init__(self, db: Session):
        self.repo = FabricacionRepository(db)
        self.materiales = MaterialesClient()
        self.inventario = InventarioClient()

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
        material_id = self._material_id(datos.referencia_material)
        await self._consultar_material(material_id)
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

    async def validar(self, fabricacion_id: str) -> tuple[Fabricacion, list[dict]]:

        entity = self.repo.get(fabricacion_id)

        if entity is None:
            raise DomainError("No se encontró la orden", 404)

        if entity.estado != EstadoFabricacion.REGISTRADA:
            raise DomainError(
                "Solo se pueden validar órdenes en estado Registrada",
                409,
            )

        if entity.insumos_terceros:
            raise DomainError(
                "No se pueden validar insumos de terceros sin su código de artículo en Inventario",
                409,
            )

        formula = await self.formula(fabricacion_id)

        faltantes = []
        requerimientos: dict[tuple[str, str], Decimal] = {}

        for insumo in formula["insumos"]:
            codigo = insumo["codigoMaterial"]
            unidad = insumo["unidadMedida"]

            requerido = Decimal(str(insumo["cantidadPorUnidad"])) * entity.cantidad

            clave = (codigo, unidad)

            total = requerimientos.get(clave, Decimal(0)) + requerido

            if not math.isfinite(float(total)):
                raise DomainError(
                    "La cantidad requerida de material excede el límite permitido",
                    409,
                )

            requerimientos[clave] = total

        for (codigo, unidad), requerido in requerimientos.items():
            try:
                stock = await self.inventario.consultar_disponibilidad(codigo)

                disponible = stock.get("disponible")

                if (
                    isinstance(disponible, bool)
                    or not isinstance(disponible, (int, float))
                    or disponible < 0
                    or (isinstance(disponible, float) and not math.isfinite(disponible))
                    or (
                        stock.get("unidadMedida") is not None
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
                faltantes.append(
                    {
                        "codigoMaterial": codigo,
                        "requerido": float(requerido),
                        "disponible": float(disponible_decimal),
                        "faltante": float(requerido - disponible_decimal),
                    }
                )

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
            campo in cambios and getattr(entity, campo) != cambios[campo]
            for campo in (
                "cantidad",
                "especificaciones",
                "especificaciones_tecnicas",
                "insumos_terceros",
            )
        )

        for campo, valor in cambios.items():
            setattr(entity, campo, valor)

        if entity.estado == EstadoFabricacion.VALIDADA and requiere_revalidacion:
            entity.estado = EstadoFabricacion.REGISTRADA

        return self.repo.save(entity)

    async def iniciar(self, fabricacion_id: str, usuario: dict[str, object]) -> Fabricacion:
        entity = self._get(fabricacion_id)

        rol = usuario.get("role")
        if rol == "FABRICANTE":
            usuario_id = usuario.get("sub")
            if not isinstance(usuario_id, str) or usuario_id != entity.fabricante_id:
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

        try:
            formula_id = self._formula_id(entity.referencia_material)
            formula = await self.materiales.obtener_formula(formula_id)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise DomainError(
                    "No existe una fórmula para esa referencia",
                    404,
                ) from exc

            raise DomainError(
                "El módulo de Materiales no está disponible por el momento",
                503,
            ) from exc

        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise DomainError(
                "El módulo de Materiales no está disponible por el momento",
                503,
            ) from exc

        entity.iniciar(formula)
        return self.repo.save(entity)

    async def formula(self, fabricacion_id: str) -> dict:
        entity = self._get(fabricacion_id)

        try:
            formula_id = self._formula_id(entity.referencia_material)
            formula = await self.materiales.obtener_formula(formula_id)

        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == 404:
                raise DomainError("No existe una fórmula para esa referencia", 404) from exc

            raise DomainError(
                "El módulo de Materiales no está disponible por el momento", 503
            ) from exc

        except (httpx.HTTPError, TypeError, ValueError) as exc:
            raise DomainError(
                "El módulo de Materiales no está disponible por el momento",
                503,
            ) from exc

        if not formula:
            raise DomainError("No existe una fórmula para esa referencia", 404)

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
                or (isinstance(cantidad, float) and not math.isfinite(cantidad))
            ):
                raise DomainError("La fórmula está incompleta", 409)

            insumos.append(
                {
                    "codigoMaterial": insumo["codigo"],
                    "descripcion": insumo["descripcion"],
                    "cantidadPorUnidad": cantidad,
                    "unidadMedida": insumo["unidad"],
                }
            )

        return {"referenciaProducto": entity.referencia_material, "insumos": insumos}

    async def cerrar(self, fabricacion_id: str, data: CierreCreate | None = None) -> Fabricacion:
        """HU_CSFAB_02: cierre irreversible + reporte a Inventario.

        El cierre se persiste *antes* de llamar a Inventario, de modo que un fallo de
        sincronización nunca pierde la información del cierre.
        """
        entity = self._get_orden(fabricacion_id)
        entity.asegurar_en_proceso()
        data = data or CierreCreate()
        datos = validar_datos_cierre(
            data.cantidad_producida, data.fecha_cierre, entity.cantidad, _hoy()
        )
        entity.cerrar(datos.cantidad_producida, datos.fecha_cierre)
        self.repo.save(entity)
        await self._reportar_a_inventario(entity)
        return self.repo.save(entity)

    async def sincronizar(self, fabricacion_id: str) -> Fabricacion:
        entity = self._get_orden(fabricacion_id)
        entity.preparar_reintento_sincronizacion()
        confirmado = await self._reportar_a_inventario(entity)
        self.repo.save(entity)
        if not confirmado:
            raise DomainError(MSG_INVENTARIO_NO_DISPONIBLE, 503)
        return entity

    async def _reportar_a_inventario(self, entity: Fabricacion) -> bool:
        """Envía el cierre a Inventario: 1) ingreso del producto terminado y 2) descuentos.

        Son dos operaciones independientes en Inventario. El progreso se guarda en la orden
        (`inventario_ingreso_confirmado`, `inventario_salida_pendiente`) para que un reintento
        solo envíe lo que falta y nunca duplique existencias ya registradas.
        """
        cantidad, fecha = entity.cantidad_producida, entity.fecha_cierre
        if cantidad is None or fecha is None:
            raise DomainError("La orden no tiene datos de cierre para sincronizar", 409)

        confirmado = await self._reportar_ingreso(entity, cantidad, fecha)
        if confirmado:
            confirmado = await self._reportar_salida(entity, cantidad, fecha)
        if confirmado:
            entity.marcar_sincronizada()
        else:
            entity.marcar_no_sincronizada()
        return confirmado

    async def _reportar_ingreso(self, entity: Fabricacion, cantidad: int, fecha: date) -> bool:
        if entity.inventario_ingreso_confirmado:
            return True
        try:
            await self.inventario.registrar_ingreso_fabricacion(
                referencia_fabricacion=entity.id,
                codigo_producto=entity.referencia_material,
                cantidad=cantidad,
                fecha=fecha,
            )
        except _ERRORES_INVENTARIO:
            return False
        entity.inventario_ingreso_confirmado = True
        self.repo.save(entity)
        return True

    async def _reportar_salida(self, entity: Fabricacion, cantidad: int, fecha: date) -> bool:
        pendientes = entity.inventario_salida_pendiente
        if pendientes is None:
            try:
                pendientes = await self._calcular_lineas_salida(entity, cantidad)
            except _ERRORES_INVENTARIO:
                return False
            entity.inventario_salida_pendiente = pendientes
            self.repo.save(entity)

        restantes: list[dict[str, Any]] = []
        completo = True
        for inicio in range(0, len(pendientes), MAX_LINEAS_SALIDA):
            lote = pendientes[inicio : inicio + MAX_LINEAS_SALIDA]
            if not completo:
                restantes.extend(lote)
                continue
            try:
                rechazadas = await self.inventario.registrar_salida_fabricacion(
                    referencia_fabricacion=entity.id, fecha=fecha, lineas=lote
                )
            except _ERRORES_INVENTARIO:
                completo = False
                restantes.extend(lote)
                continue
            if rechazadas:
                completo = False
                restantes.extend(_lineas_rechazadas(lote, rechazadas))

        if restantes != pendientes:
            entity.inventario_salida_pendiente = restantes
            self.repo.save(entity)
        return completo

    async def _calcular_lineas_salida(
        self, entity: Fabricacion, cantidad_producida: int
    ) -> list[dict[str, Any]]:
        """Líneas de descuento: fórmula x cantidad producida + insumos de terceros declarados."""
        acumulado: dict[str, Decimal] = {}

        snapshot = entity.formula_snapshot or {}
        items = snapshot.get("items") if isinstance(snapshot, dict) else None
        for item in items if isinstance(items, list) else []:
            codigo = item.get("codigo") if isinstance(item, dict) else None
            por_unidad = item.get("cantidad") if isinstance(item, dict) else None
            if (
                not isinstance(codigo, str)
                or isinstance(por_unidad, bool)
                or not isinstance(por_unidad, (int, float))
            ):
                raise InventarioNoConfirmoError("La fórmula de la orden tiene un insumo inválido")
            acumulado[codigo] = acumulado.get(codigo, Decimal(0)) + (
                Decimal(str(por_unidad)) * cantidad_producida
            )

        # Insumos de terceros: se asume que se consumió exactamente lo declarado en la orden.
        for insumo in entity.insumos_terceros or []:
            codigo = await self.inventario.resolver_codigo_articulo_tercero(insumo["tipo"])
            acumulado[codigo] = acumulado.get(codigo, Decimal(0)) + Decimal(str(insumo["cantidad"]))

        return [
            {"codigo": codigo, "cantidad": _numero(total)} for codigo, total in acumulado.items()
        ]

    def obtener(self, fabricacion_id: str) -> Fabricacion:
        return self._get(fabricacion_id)

    def listar(self, page: int, estado: str | None) -> list[Fabricacion]:
        return self.repo.list((page - 1) * 20, 20, estado)

    def _get_orden(self, fabricacion_id: str) -> Fabricacion:
        entity = self.repo.get(fabricacion_id)
        if entity is None:
            raise DomainError(MSG_ORDEN_NO_ENCONTRADA, 404)
        return entity

    def _get(self, fabricacion_id: str) -> Fabricacion:
        entity = self.repo.get(fabricacion_id)
        if entity is None:
            raise DomainError("Fabricación no encontrada", 404)
        return entity

    @staticmethod
    def _formula_id(referencia_producto: str) -> str:
        if settings.external_mode != "mock":
            raise DomainError(
                "Materiales debe confirmar cómo se obtiene el ID de fórmula a partir de referenciaProducto",
                503,
            )
        return referencia_producto

    @staticmethod
    def _material_id(referencia_producto: str) -> str:
        if settings.external_mode != "mock":
            raise DomainError(
                "Materiales debe confirmar si referenciaProducto es el ID del material o su SKU",
                503,
            )
        return referencia_producto
