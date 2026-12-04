from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import EstadoFabricacion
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
        if not entity.id:
            entity.id = self.siguiente_id()
        model = self.db.get(FabricacionModel, entity.id)
        data = {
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
            "formula_version": entity.formula_version,
            "formula_snapshot": entity.formula_snapshot,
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
        if model is None:
            model = FabricacionModel(id=entity.id, **data)
            self.db.add(model)
        else:
            for key, value in data.items():
                setattr(model, key, value)
        try:
            self.db.commit()
        except IntegrityError:
            self.db.rollback()
            if entity.notificacion_origen_id:
                self.verificar_notificacion_no_registrada(entity.notificacion_origen_id)
            raise
        self.db.refresh(model)
        return self.to_entity(model)

    def save_cierre(self, entity: Fabricacion) -> None:
        revision = entity.revision_cierre
        stmt = (
            update(FabricacionModel)
            .where(
                FabricacionModel.id == entity.id,
                FabricacionModel.revision_cierre == revision,
            )
            .values(
                estado=entity.estado,
                sincronizacion=entity.sincronizacion,
                closed_at=entity.closed_at,
                cantidad_producida=entity.cantidad_producida,
                inventario_ingreso_confirmado=entity.inventario_ingreso_confirmado,
                inventario_salida_pendiente=entity.inventario_salida_pendiente,
                fecha_cierre=entity.fecha_cierre,
                referencia_fabricacion=entity.referencia_fabricacion,
                ingreso_inventario=entity.ingreso_inventario,
                salida_inventario=entity.salida_inventario,
                sync_attempts=entity.sync_attempts,
                revision_cierre=revision + 1,
            )
            .returning(FabricacionModel.id)
        )
        if self.db.execute(stmt).scalar_one_or_none() is None:
            self.db.rollback()
            raise DomainError("El cierre fue actualizado por otra solicitud", 409)
        self.db.commit()
        entity.revision_cierre += 1

    def get(self, fabricacion_id: str) -> Fabricacion | None:
        model = self.db.get(FabricacionModel, fabricacion_id)
        return self.to_entity(model) if model else None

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

    def buscar_orden_que_cubre_demanda(
        self,
        referencia_material: str,
        cantidad: int,
    ) -> Fabricacion | None:
        stmt = (
            select(FabricacionModel)
            .where(
                FabricacionModel.referencia_material == referencia_material,
                FabricacionModel.estado != EstadoFabricacion.CERRADA,
                FabricacionModel.cantidad >= cantidad,
            )
            .order_by(
                FabricacionModel.created_at.asc(),
                FabricacionModel.id.asc(),
            )
            .limit(1)
        )

        model = self.db.scalars(stmt).first()

        return self.to_entity(model) if model else None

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
        entity.formula_version = model.formula_version
        entity.formula_snapshot = model.formula_snapshot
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
