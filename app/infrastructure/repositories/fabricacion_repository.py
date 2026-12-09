from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import String, case, cast, false, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.sql.elements import ColumnElement

from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion, TipoProducto
from app.domain.validators import FiltrosOrdenes
from app.infrastructure.database.models import FabricacionModel, SecuenciaOrdenModel


class FabricacionRepository:
    def __init__(self, db: Session):
        self.db = db

    def siguiente_id(self) -> str:
        """Reserva el siguiente consecutivo (único, atómico y sin reutilización)."""
        secuencia = SecuenciaOrdenModel()
        self.db.add(secuencia)
        self.db.flush()
        return f"ORD-{secuencia.numero:06d}"

    def save(self, entity: Fabricacion) -> Fabricacion:
        data: dict[str, object] = {
            "referencia_material": entity.referencia_material,
            "notificacion_origen_id": entity.notificacion_origen_id,
            "tipo_producto": entity.tipo_producto,
            "cantidad": entity.cantidad,
            "observaciones": entity.observaciones,
            "fabricante_id": entity.fabricante_id,
            "especificaciones_tecnicas": entity.especificaciones_tecnicas,
            "insumos_terceros": entity.insumos_terceros or [],
            "estado": entity.estado,
            "sincronizacion": entity.sincronizacion,
            "ensamblaje_cadena": entity.ensamblaje_cadena,
            "formula_id": entity.formula_id,
            "formula_version": entity.formula_version,
            "formula_snapshot": entity.formula_snapshot,
            "modo_produccion": entity.modo_produccion,
            "created_at": entity.created_at,
            "started_at": entity.started_at,
            "closed_at": entity.closed_at,
            "sync_attempts": entity.sync_attempts,
            "cantidad_producida": entity.cantidad_producida,
            "fecha_cierre": entity.fecha_cierre,
            "inventario_ingreso_confirmado": entity.inventario_ingreso_confirmado,
            "inventario_salida_pendiente": entity.inventario_salida_pendiente,
            "especificaciones": entity.especificaciones,
        }
        if entity.id:
            return self._actualizar(entity, data, "La orden fue actualizada por otra solicitud")

        entity.id = self.siguiente_id()
        model = FabricacionModel(id=entity.id, **data)
        self.db.add(model)
        try:
            self.db.flush()
            guardada = self.to_entity(model)
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            if entity.notificacion_origen_id:
                self.verificar_notificacion_no_registrada(entity.notificacion_origen_id)
            raise
        return guardada

    def save_cierre(self, entity: Fabricacion) -> None:
        self._actualizar(entity, {
            "estado": entity.estado,
            "sincronizacion": entity.sincronizacion,
            "closed_at": entity.closed_at,
            "cantidad_producida": entity.cantidad_producida,
            "inventario_ingreso_confirmado": entity.inventario_ingreso_confirmado,
            "inventario_salida_pendiente": entity.inventario_salida_pendiente,
            "fecha_cierre": entity.fecha_cierre,
            "referencia_fabricacion": entity.referencia_fabricacion,
            "ingreso_inventario": entity.ingreso_inventario,
            "salida_inventario": entity.salida_inventario,
            "sync_attempts": entity.sync_attempts,
        }, "El cierre fue actualizado por otra solicitud")

    def _actualizar(
        self, entity: Fabricacion, datos: dict[str, object], conflicto: str,
    ) -> Fabricacion:
        revision = entity.revision_cierre
        stmt = (
            update(FabricacionModel)
            .where(
                FabricacionModel.id == entity.id,
                FabricacionModel.revision_cierre == revision,
            )
            .values(**datos, revision_cierre=revision + 1)
            .returning(FabricacionModel)
        )
        model = self.db.execute(
            stmt, execution_options={"populate_existing": True}
        ).scalar_one_or_none()
        if model is None:
            self.db.rollback()
            raise DomainError(conflicto, 409)
        guardada = self.to_entity(model)
        self.db.commit()
        entity.revision_cierre = guardada.revision_cierre
        return guardada

    @contextmanager
    def bloquear_demanda(self, referencia_material: str) -> Iterator[None]:
        """Serializa las altas y los cambios de cantidad con la consulta de demanda de HU09."""
        try:
            if self.db.get_bind().dialect.name == "postgresql":
                clave = func.hashtextextended(f"fabricacion:demanda:{referencia_material}", 0)
                self.db.execute(select(func.pg_advisory_xact_lock(clave)))
            else:
                # SQLite serializa escritores. Adquiere el bloqueo sin cambiar filas.
                self.db.execute(update(FabricacionModel).where(false()).values(revision_cierre=0))
            yield
        except Exception:
            self.db.rollback()
            raise

    def get(self, fabricacion_id: str) -> Fabricacion | None:
        model = self.db.get(FabricacionModel, fabricacion_id, populate_existing=True)
        return self.to_entity(model) if model else None

    def finalizar_lectura(self) -> None:
        """Libera la sesión de lectura de la solicitud una vez materializada la captura."""
        self.db.rollback()

    def verificar_revision(self, entity: Fabricacion) -> None:
        try:
            revision = self.db.scalar(
                select(FabricacionModel.revision_cierre).where(FabricacionModel.id == entity.id)
            )
        finally:
            self.finalizar_lectura()
        if revision != entity.revision_cierre:
            raise DomainError("La orden fue actualizada por otra solicitud", 409)

    def verificar_notificacion_previa(self, notificacion_id: str) -> None:
        # Cierra la transaccion de lectura antes de consultar los servicios externos.
        with Session(self.db.get_bind()) as consulta:
            FabricacionRepository(consulta).verificar_notificacion_no_registrada(notificacion_id)

    def verificar_notificacion_no_registrada(self, notificacion_id: str) -> None:
        orden_id = self.db.scalar(
            select(FabricacionModel.id).where(
                FabricacionModel.notificacion_origen_id == notificacion_id
            )
        )
        if orden_id is not None:
            raise DomainError(
                "Ya existe una orden para esta notificación", 409,
                {"ordenId": orden_id, "notificacionId": notificacion_id,
                 "puedeMarcarComoAtendida": False},
            )

    def cobertura_demanda(self, referencia_material: str, modo: str) -> tuple[int, list[str]]:
        orden = FabricacionModel
        modo_compatible = orden.modo_produccion == modo
        if modo == "http":
            # En HTTP la asociación explícita y la captura deben corresponder al mismo plan.
            producible = (orden.tipo_producto == TipoProducto.CUCHILLA) & orden.formula_id.is_not(None)
            captura_compatible = orden.formula_snapshot["formulaId"].as_string() == orden.formula_id
        else:
            producible = (orden.tipo_producto == TipoProducto.CUCHILLA) | ~orden.ensamblaje_cadena
            modo_compatible = or_(modo_compatible, orden.modo_produccion.is_(None))
            captura_compatible = cast(orden.formula_snapshot, String).not_in(("null", "{}"))

        stmt = (
            select(orden.id, orden.cantidad)
            .where(
                orden.referencia_material == referencia_material,
                producible,
                or_(
                    orden.estado == EstadoFabricacion.REGISTRADA,
                    orden.estado.in_((EstadoFabricacion.VALIDADA, EstadoFabricacion.EN_PROCESO))
                    & modo_compatible & captura_compatible,
                ),
            )
            .order_by(orden.cantidad.desc(), orden.created_at, orden.id)
        )
        ordenes = self.db.execute(stmt).all()
        return sum(cantidad for _, cantidad in ordenes), [orden_id for orden_id, _ in ordenes]

    @staticmethod
    def _condiciones_listado(filtros: FiltrosOrdenes) -> list[ColumnElement[bool]]:
        condiciones = []
        if filtros.estado is not None:
            condiciones.append(FabricacionModel.estado == filtros.estado)
        if filtros.tipo is not None:
            condiciones.append(FabricacionModel.tipo_producto == filtros.tipo)
        if filtros.referencia is not None:
            condiciones.append(FabricacionModel.referencia_material == filtros.referencia)
        if filtros.desde is not None:
            condiciones.append(FabricacionModel.created_at >= filtros.desde)
        if filtros.hasta_exclusiva is not None:
            condiciones.append(FabricacionModel.created_at < filtros.hasta_exclusiva)
        if filtros.urgencia:
            condiciones.append(FabricacionModel.estado.in_(
                (EstadoFabricacion.REGISTRADA, EstadoFabricacion.VALIDADA)
            ))
        return condiciones

    def referencias_para_urgencia(self, filtros: FiltrosOrdenes) -> list[str]:
        consulta = (
            select(FabricacionModel.referencia_material)
            .where(*self._condiciones_listado(filtros))
            .distinct()
            .order_by(FabricacionModel.referencia_material)
        )
        # Finaliza la transaccion de lectura antes de consultar Inventario.
        with self.db.begin():
            return list(self.db.scalars(consulta))

    def listar_resumen(
        self, filtros: FiltrosOrdenes, offset: int, limite: int,
        prioridad: dict[str, int] | None = None,
    ) -> tuple[list[dict], int]:
        condiciones = self._condiciones_listado(filtros)
        if prioridad is not None:
            condiciones.append(FabricacionModel.referencia_material.in_(prioridad))
        total = self.db.scalar(
            select(func.count()).select_from(FabricacionModel).where(*condiciones)
        ) or 0
        if offset >= total:
            return [], total

        consulta = select(
            FabricacionModel.id,
            FabricacionModel.tipo_producto.label("tipoProducto"),
            FabricacionModel.referencia_material.label("referenciaProducto"),
            FabricacionModel.cantidad,
            FabricacionModel.estado,
            FabricacionModel.created_at.label("fechaRegistro"),
        ).where(*condiciones)
        if prioridad is not None:
            consulta = consulta.order_by(case(prioridad, value=FabricacionModel.referencia_material))
        consulta = consulta.order_by(
            FabricacionModel.created_at.desc(), FabricacionModel.id.desc(),
        ).offset(offset).limit(limite)
        return [dict(fila) for fila in self.db.execute(consulta).mappings()], total

    def list(self, offset: int, limit: int, estado: str | None = None) -> list[Fabricacion]:
        stmt = select(FabricacionModel)
        if estado:
            stmt = stmt.where(FabricacionModel.estado == estado)
        stmt = stmt.order_by(FabricacionModel.created_at.desc()).offset(offset).limit(limit)
        return [self.to_entity(m) for m in self.db.scalars(stmt).all()]

    @staticmethod
    def to_entity(model: FabricacionModel) -> Fabricacion:
        entity = Fabricacion(
            referencia_material=model.referencia_material,
            notificacion_origen_id=model.notificacion_origen_id,
            tipo_producto=model.tipo_producto,
            cantidad=model.cantidad,
            observaciones=model.observaciones,
            fabricante_id=model.fabricante_id,
            especificaciones_tecnicas=model.especificaciones_tecnicas,
            id=model.id,
            especificaciones=model.especificaciones or {},
            insumos_terceros=model.insumos_terceros or [],
        )
        entity.estado = model.estado
        entity.sincronizacion = model.sincronizacion
        entity.ensamblaje_cadena = model.ensamblaje_cadena
        entity.formula_id = model.formula_id
        entity.formula_version = model.formula_version
        entity.formula_snapshot = model.formula_snapshot
        entity.modo_produccion = model.modo_produccion
        entity.created_at = model.created_at
        entity.started_at = model.started_at
        entity.closed_at = model.closed_at
        entity.sync_attempts = model.sync_attempts
        entity.cantidad_producida = model.cantidad_producida
        entity.fecha_cierre = model.fecha_cierre
        entity.inventario_ingreso_confirmado = bool(model.inventario_ingreso_confirmado)
        entity.inventario_salida_pendiente = model.inventario_salida_pendiente
        entity.referencia_fabricacion = model.referencia_fabricacion
        entity.ingreso_inventario = model.ingreso_inventario
        entity.salida_inventario = model.salida_inventario
        entity.revision_cierre = model.revision_cierre
        return entity
