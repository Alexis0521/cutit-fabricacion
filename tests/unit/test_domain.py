from datetime import date

import pytest

from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)


def make_order():
    return Fabricacion("MAT-1", TipoProducto.CADENA, 2)


def test_quantity_must_be_positive():
    with pytest.raises(DomainError):
        Fabricacion("MAT-1", TipoProducto.CADENA, 0)


def test_observations_max_length():
    with pytest.raises(DomainError):
        Fabricacion("MAT-1", TipoProducto.CADENA, 1, "x" * 251)


def test_valid_transition():
    order = make_order()
    order.validar()
    assert order.estado == EstadoFabricacion.VALIDADA


def test_cannot_validate_twice():
    order = make_order()
    order.validar()
    with pytest.raises(DomainError):
        order.validar()


def test_start_captures_formula_version():
    order = make_order()
    order.validar()
    order.iniciar({"estado": "APROBADA", "version": "2", "items": [{"codigo": "A"}]})
    assert order.estado == EstadoFabricacion.EN_PROCESO
    assert order.formula_version == "2"
    assert order.formula_snapshot["version"] == "2"


def test_start_requires_approved_formula():
    order = make_order()
    order.validar()
    with pytest.raises(DomainError):
        order.iniciar({"estado": "BORRADOR", "version": "2"})


def test_start_requires_formula_version():
    order = make_order()
    order.validar()
    with pytest.raises(DomainError):
        order.iniciar({"estado": "APROBADA"})


def en_proceso(cantidad: int = 2) -> Fabricacion:
    order = Fabricacion("MAT-1", TipoProducto.CADENA, cantidad)
    order.validar()
    order.iniciar({"estado": "APROBADA", "version": "1", "items": []})
    return order


def test_cerrar_deja_la_orden_cerrada_y_pendiente_de_sincronizar():
    order = en_proceso()

    order.cerrar(2, date(2026, 10, 20))

    assert order.estado == EstadoFabricacion.CERRADA
    assert order.sincronizacion == EstadoSincronizacion.PENDIENTE
    assert order.cantidad_producida == 2
    assert order.fecha_cierre == date(2026, 10, 20)
    assert order.closed_at is not None
    assert order.sync_attempts == 1
    assert order.inventario_ingreso_confirmado is False
    assert order.inventario_salida_pendiente is None


@pytest.mark.parametrize("estado", ["REGISTRADA", "VALIDADA", "CERRADA"])
def test_cerrar_exige_estado_en_proceso(estado):
    order = en_proceso()
    order.estado = EstadoFabricacion[estado]

    with pytest.raises(DomainError) as error:
        order.cerrar(2, date(2026, 10, 20))

    assert (error.value.status_code, error.value.message) == (
        409,
        "No es posible cerrar la orden en su estado actual",
    )
    assert order.cantidad_producida is None


def test_cierre_es_irreversible():
    order = en_proceso()
    order.cerrar(2, date(2026, 10, 20))

    with pytest.raises(DomainError) as error:
        order.cerrar(2, date(2026, 10, 21))

    assert error.value.status_code == 409
    assert order.fecha_cierre == date(2026, 10, 20)


def test_cerrar_exige_cantidad_igual_a_la_de_la_orden():
    order = en_proceso(cantidad=2)

    with pytest.raises(DomainError) as error:
        order.cerrar(3, date(2026, 10, 20))

    assert (error.value.status_code, error.value.message) == (
        422,
        "La cantidad producida debe ser igual a la cantidad de la orden",
    )
    assert order.estado == EstadoFabricacion.EN_PROCESO


def test_no_sincronizada_conserva_el_cierre_y_se_puede_sincronizar_despues():
    order = en_proceso()
    order.cerrar(2, date(2026, 10, 20))

    order.marcar_no_sincronizada()

    assert order.estado == EstadoFabricacion.CERRADA
    assert order.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert order.cantidad_producida == 2

    order.preparar_reintento_sincronizacion()
    order.marcar_sincronizada()

    assert order.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert order.sync_attempts == 2


def test_reintento_exige_orden_cerrada():
    order = en_proceso()

    with pytest.raises(DomainError) as error:
        order.preparar_reintento_sincronizacion()

    assert (error.value.status_code, error.value.message) == (
        409,
        "La orden aún no ha sido cerrada",
    )


def test_reintento_rechaza_orden_ya_sincronizada():
    order = en_proceso()
    order.cerrar(2, date(2026, 10, 20))
    order.marcar_sincronizada()

    with pytest.raises(DomainError) as error:
        order.preparar_reintento_sincronizacion()

    assert (error.value.status_code, error.value.message) == (
        409,
        "La orden no requiere sincronización",
    )
