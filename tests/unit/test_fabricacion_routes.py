from datetime import UTC, date, datetime
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api.dependencies import get_fabricacion_service
from app.application.services.fabricacion_service import FabricacionService
from app.core.exceptions import DomainError
from app.core.security import current_user
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)
from app.main import app

ID_ORDEN = "ORD-000123"


@pytest.fixture
def api_client():
    previous_overrides = app.dependency_overrides.copy()
    service = Mock(spec=FabricacionService)
    app.dependency_overrides[get_fabricacion_service] = lambda: service
    app.dependency_overrides[current_user] = lambda: {"role": "GERENTE_FABRICACION"}

    yield TestClient(app), service

    app.dependency_overrides.clear()
    app.dependency_overrides.update(previous_overrides)


def make_fabricacion(
    estado: EstadoFabricacion = EstadoFabricacion.REGISTRADA,
    sincronizacion: EstadoSincronizacion = EstadoSincronizacion.PENDIENTE,
    formula_snapshot: dict | None = None,
    fabricante_id: str | None = None,
) -> Fabricacion:
    return Fabricacion(
        referencia_material="MAT-1",
        tipo_producto=TipoProducto.CADENA,
        cantidad=3,
        observaciones="Orden urgente",
        id="ORD-000123",
        estado=estado,
        sincronizacion=sincronizacion,
        formula_version="2" if formula_snapshot else None,
        formula_snapshot=formula_snapshot,
        fabricante_id=fabricante_id,
    )


def fabricacion_json(entity: Fabricacion) -> dict:
    def serialize_datetime(value: datetime) -> str:
        return value.isoformat().replace("+00:00", "Z")

    return {
        "id": str(entity.id),
        "referencia_material": entity.referencia_material,
        "tipo_producto": entity.tipo_producto.value,
        "cantidad": entity.cantidad,
        "observaciones": entity.observaciones,
        "estado": entity.estado.value,
        "sincronizacion": entity.sincronizacion.value,
        "formula_version": entity.formula_version,
        "created_at": serialize_datetime(entity.created_at),
        "started_at": serialize_datetime(entity.started_at) if entity.started_at else None,
        "closed_at": serialize_datetime(entity.closed_at) if entity.closed_at else None,
        "sync_attempts": entity.sync_attempts,
        "especificaciones": entity.especificaciones,
        "insumos_terceros": entity.insumos_terceros,
    }


PAYLOAD_VALIDO = {
    "tipoProducto": "Cadena",
    "referenciaProducto": "CAD-3/8-050",
    "cantidad": 20,
    "especificaciones": {"paso": "3/8", "calibre": "0.050"},
    "insumosTerceros": [{"tipo": "Motosierra", "cantidad": 20}],
    "observaciones": "texto",
}


@pytest.fixture
def fabricante_client(api_client):
    client, service = api_client
    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE",
        "sub": "fab-1",
    }
    return client, service


def test_registrar_devuelve_201_con_id_y_estado(fabricante_client):
    client, service = fabricante_client
    service.registrar.return_value = make_fabricacion()

    response = client.post("/fabricaciones", json=PAYLOAD_VALIDO)

    assert response.status_code == 201
    assert response.json() == {
        "mensaje": "Orden de fabricación registrada correctamente",
        "id": "ORD-000123",
        "estado": "Registrada",
    }
    entrada = service.registrar.await_args.args[0]
    assert entrada.tipo_producto == "Cadena"
    assert entrada.referencia_material == "CAD-3/8-050"
    assert entrada.especificaciones == {"paso": "3/8", "calibre": "0.050"}
    assert entrada.insumos_terceros == [{"tipo": "Motosierra", "cantidad": 20}]


def test_registrar_assigns_order_to_authenticated_manufacturer(api_client):
    client, service = api_client
    service.registrar.return_value = make_fabricacion(fabricante_id="fab-1")
    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE",
        "sub": "fab-1",
    }

    response = client.post(
        "/fabricaciones",
        json={
            "referencia_material": "MAT-1",
            "tipo_producto": "Cadena",
            "cantidad": 3,
            "fabricante_id": "fab-otro",
        },
    )

    assert response.status_code == 201
    assert service.registrar.await_args.args[0].model_dump().get(
        "fabricante_id"
    ) is None
    assert service.registrar.await_args.kwargs["fabricante_id"] == "fab-1"


def test_gerente_no_puede_registrar_orden(api_client):
    client, service = api_client

    response = client.post(
        "/fabricaciones",
        json={
            "referencia_material": "MAT-1",
            "tipo_producto": "Cadena",
            "cantidad": 3,
            "fabricante_id": "fab-1",
        },
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "No tiene autorización para realizar esta operación"}
    service.registrar.assert_not_awaited()


def test_manufacturer_without_subject_cannot_register_order(api_client):
    client, service = api_client
    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE"
    }

    response = client.post(
        "/fabricaciones",
        json={
            "referencia_material": "MAT-1",
            "tipo_producto": "Cadena",
            "cantidad": 3,
        },
    )

    assert response.status_code == 403
    service.registrar.assert_not_awaited()


@pytest.mark.parametrize(
    "payload",
    [
        {"cantidad": 5},
        {"especificaciones": {"paso": "3/8"}},
        {"especificaciones_tecnicas": "Acero inoxidable"},
        {"insumos_terceros": [{"tipo": "Kit complementario", "cantidad": 4}]},
        {"observaciones": "Prioridad alta"},
    ],
)
def test_modificar_acepta_campos_editables(api_client, payload):
    client, service = api_client
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service.modificar.return_value = entity

    response = client.patch(
        f"/fabricaciones/{entity.id}",
        json=payload,
    )

    assert response.status_code == 200
    assert response.json() == {
        "mensaje": "Orden de fabricación modificada correctamente",
        "id": str(entity.id),
        "estado": "Validada",
    }
    service.modificar.assert_called_once()
    assert service.modificar.call_args.args[0] == entity.id
    assert service.modificar.call_args.args[1].model_dump(
        exclude_unset=True
    ) == payload


def test_modificar_permite_fabricante_autenticado(api_client):
    client, service = api_client
    entity = make_fabricacion()
    service.modificar.return_value = entity
    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE",
        "sub": "fab-1",
    }

    response = client.patch(
        f"/fabricaciones/{entity.id}",
        json={"cantidad": 5},
    )

    assert response.status_code == 200
    service.modificar.assert_called_once()


@pytest.mark.parametrize(
    "campo",
    ["id", "tipoProducto", "tipo_producto", "referenciaProducto", "referencia_material", "referencia_producto"],
)
def test_modificar_rechaza_campos_no_modificables(api_client, campo):
    client, service = api_client

    response = client.patch(
        f"/fabricaciones/{uuid4()}",
        json={campo: "no modificable"},
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "El tipo de producto y la referencia no se pueden modificar"}
    service.modificar.assert_not_called()


@pytest.mark.parametrize(
    ("payload", "mensaje"),
    [
        (None, "No se indicó ningún dato a modificar"),
        ({}, "No se indicó ningún dato a modificar"),
        *[
            ({"cantidad": valor}, "La cantidad debe ser un número entero mayor que cero")
            for valor in (0, -1, True, 2.5, "8", None)
        ],
        *[
            ({campo: valor}, "Faltan las especificaciones técnicas")
            for campo, valor in (
                ("especificaciones", {}), ("especificaciones", None),
                ("especificaciones", {"paso": []}), ("especificaciones", {"": "3/8"}),
                ("especificaciones_tecnicas", ""), ("especificaciones_tecnicas", "   "),
                ("especificaciones_tecnicas", None),
            )
        ],
        *[
            ({campo: valor}, "Los insumos de terceros no son válidos")
            for campo, valor in (
                ("insumos_terceros", "no es una lista"),
                ("insumosTerceros", [{"tipo": "Tornillo", "cantidad": 1}]),
                ("insumosTerceros", [{"tipo": "Motosierra", "cantidad": -5}]),
                ("insumosTerceros", [{"tipo": "Kit complementario"}]),
                ("insumosTerceros", [{"cantidad": 2}]),
            )
        ],
        ({"observaciones": "x" * 251}, "Las observaciones no pueden superar 250 caracteres"),
    ],
)
def test_modificar_rechaza_body_vacio_y_datos_invalidos(api_client, payload, mensaje):
    client, service = api_client
    response = client.patch(f"/fabricaciones/{uuid4()}", json=payload)

    assert response.status_code == 422
    assert response.json() == {"detail": mensaje}
    service.modificar.assert_not_called()


def test_modificar_orden_inexistente_devuelve_404(api_client):
    client, service = api_client
    service.modificar.side_effect = DomainError(
        "No se encontró la orden",
        404,
    )

    response = client.patch(
        f"/fabricaciones/{uuid4()}",
        json={"cantidad": 5},
    )

    assert response.status_code == 404
    assert response.json() == {"detail": "No se encontró la orden"}


def test_modificar_estado_no_permitido_devuelve_409(api_client):
    client, service = api_client
    service.modificar.side_effect = DomainError(
        "La orden ya inició su producción y no puede modificarse",
        409,
    )

    response = client.patch(
        f"/fabricaciones/{uuid4()}",
        json={"cantidad": 5},
    )

    assert response.status_code == 409
    assert response.json() == {"detail": "La orden ya inició su producción y no puede modificarse"}


@pytest.mark.parametrize(
    "rol",
    ["ENCARGADO_ENSAMBLE", "SIN_PERMISOS"],
)
def test_modificar_rechaza_rol_sin_permisos(api_client, rol):
    client, service = api_client
    app.dependency_overrides[current_user] = lambda: {"role": rol}

    response = client.patch(
        f"/fabricaciones/{uuid4()}",
        json={"cantidad": 5},
    )

    assert response.status_code == 403
    service.modificar.assert_not_called()


def test_modificar_sin_credenciales_devuelve_401(api_client):
    client, service = api_client
    app.dependency_overrides.pop(current_user, None)

    response = client.patch(
        f"/fabricaciones/{uuid4()}",
        json={"cantidad": 5},
    )

    assert response.status_code == 401
    service.modificar.assert_not_called()


def test_modificar_error_inesperado_devuelve_500(api_client):
    client, service = api_client
    service.modificar.side_effect = RuntimeError("Error inesperado")

    response = client.patch(
        f"/fabricaciones/{uuid4()}",
        json={"cantidad": 5},
    )

    assert response.status_code == 500
    assert response.json() == {
        "detail": "La operación no pudo completarse, intente nuevamente más tarde"
    }


@pytest.mark.parametrize(
    ("status", "mensaje"),
    [
        (422, "El tipo de producto no es válido"),
        (409, "La fórmula de la referencia aún no está aprobada"),
        (503, "El módulo de Materiales no está disponible por el momento"),
    ],
)
def test_registrar_traduce_errores_de_dominio(fabricante_client, status, mensaje):
    client, service = fabricante_client
    service.registrar.side_effect = DomainError(mensaje, status)

    response = client.post("/fabricaciones", json=PAYLOAD_VALIDO)

    assert response.status_code == status
    assert response.json() == {"detail": mensaje}


def test_registrar_incluye_los_datos_faltantes_en_la_respuesta(fabricante_client):
    client, service = fabricante_client
    faltantes = [{"campo": "cantidad", "mensaje": "El campo cantidad es obligatorio"}]
    service.registrar.side_effect = DomainError(
        "Faltan datos obligatorios", 422, {"faltantes": faltantes}
    )

    response = client.post("/fabricaciones", json={"tipoProducto": "Cadena"})

    assert response.status_code == 422
    assert response.json() == {"detail": "Faltan datos obligatorios", "faltantes": faltantes}


def test_registrar_error_inesperado_devuelve_500(fabricante_client):
    client, service = fabricante_client
    service.registrar.side_effect = RuntimeError("boom")

    response = client.post("/fabricaciones", json=PAYLOAD_VALIDO)

    assert response.status_code == 500
    assert response.json() == {
        "detail": "La operación no pudo completarse, intente nuevamente más tarde"
    }


@pytest.mark.parametrize("role", ["ENCARGADO_ENSAMBLE", "SIN_PERMISOS"])
def test_registrar_rechaza_roles_distintos_de_fabricante(api_client, role):
    client, service = api_client
    app.dependency_overrides[current_user] = lambda: {"role": role}

    response = client.post("/fabricaciones", json=PAYLOAD_VALIDO)

    assert response.status_code == 403
    assert response.json() == {"detail": "No tiene autorización para realizar esta operación"}
    service.registrar.assert_not_awaited()


def test_registrar_sin_credenciales_devuelve_401():
    app.dependency_overrides.clear()

    response = TestClient(app).post("/fabricaciones", json=PAYLOAD_VALIDO)

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}


def test_validar_returns_available_result(api_client):
    client, service = api_client

    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA
    )

    service.validar.return_value = (entity, [])

    response = client.post(
        f"/fabricaciones/{entity.id}/validacion"
    )

    assert response.status_code == 200

    assert response.json() == {
        "mensaje": "Materiales disponibles: la orden puede iniciar su fabricación",
        "id": str(entity.id),
        "estado": "Validada",
    }

    service.validar.assert_awaited_once_with(entity.id)


def test_validar_returns_missing_inventory_items(api_client):
    client, service = api_client

    entity = make_fabricacion()

    missing = {
        "codigoMaterial": "MP-001",
        "requerido": 5000,
        "disponible": 3200,
        "faltante": 1800,
    }

    service.validar.return_value = (entity, [missing])

    response = client.post(
        f"/fabricaciones/{entity.id}/validacion"
    )

    assert response.status_code == 409

    assert response.json() == {
        "detail": "Materiales insuficientes para fabricar la orden",
        "faltantes": [missing],
    }


def test_validar_rechaza_estado_incorrecto(api_client):
    client, service = api_client

    service.validar.side_effect = DomainError(
        "Solo se pueden validar órdenes en estado Registrada",
        409,
    )

    response = client.post(
        f"/fabricaciones/{ID_ORDEN}/validacion"
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Solo se pueden validar órdenes en estado Registrada"
    }


@pytest.mark.parametrize(
    "modulo",
    ["Materiales", "Inventario"],
)
def test_validar_modulo_no_disponible(api_client, modulo):
    client, service = api_client

    mensaje = (
        f"El módulo de {modulo} no está disponible por el momento"
    )

    service.validar.side_effect = DomainError(mensaje, 503)

    response = client.post(
        f"/fabricaciones/{ID_ORDEN}/validacion"
    )

    assert response.status_code == 503
    assert response.json() == {"detail": mensaje}


def test_validar_error_inesperado(api_client):
    client, service = api_client

    service.validar.side_effect = RuntimeError(
        "Error inesperado"
    )

    response = client.post(
        f"/fabricaciones/{ID_ORDEN}/validacion"
    )

    assert response.status_code == 500

    assert response.json() == {
        "detail": "La operación no pudo completarse, intente nuevamente más tarde"
    }


def test_validar_maps_missing_fabricacion_to_404(api_client):
    client, service = api_client
    fabricacion_id = ID_ORDEN
    service.validar.side_effect = DomainError("Fabricación no encontrada", 404)

    response = client.post(f"/fabricaciones/{fabricacion_id}/validacion")

    assert response.status_code == 404
    assert response.json() == {"detail": "Fabricación no encontrada"}


def test_iniciar_returns_updated_fabricacion(api_client):
    client, service = api_client
    entity = make_fabricacion(
        estado=EstadoFabricacion.EN_PROCESO,
        formula_snapshot={"version": "2", "items": [{"codigo": "ACERO"}]},
    )
    service.iniciar.return_value = entity

    response = client.patch(f"/fabricaciones/{entity.id}/inicio")

    assert response.status_code == 200
    assert response.json() == {
        **fabricacion_json(entity),
        "mensaje": "La orden quedó en producción",
    }
    service.iniciar.assert_awaited_once_with(
        entity.id,
        {"role": "GERENTE_FABRICACION"},
    )


def test_iniciar_returns_service_conflict(api_client):
    client, service = api_client
    entity_id = ID_ORDEN
    service.iniciar.side_effect = DomainError("No es posible iniciar la producción de la orden en su estado actual", 409)

    response = client.patch(f"/fabricaciones/{entity_id}/inicio")

    assert response.status_code == 409
    assert response.json() == {"detail": "No es posible iniciar la producción de la orden en su estado actual"}


def test_iniciar_maps_missing_order_to_404(api_client):
    client, service = api_client
    service.iniciar.side_effect = DomainError("Fabricación no encontrada", 404)

    response = client.patch(f"/fabricaciones/{uuid4()}/inicio")

    assert response.status_code == 404
    assert response.json() == {"detail": "Fabricación no encontrada"}


def test_iniciar_maps_materiales_unavailable_to_503(api_client):
    client, service = api_client
    service.iniciar.side_effect = DomainError(
        "El módulo de Materiales no está disponible por el momento",
        503,
    )

    response = client.patch(f"/fabricaciones/{uuid4()}/inicio")

    assert response.status_code == 503
    assert response.json() == {
        "detail": "El módulo de Materiales no está disponible por el momento"
    }


def test_iniciar_maps_unexpected_error_to_500(api_client):
    client, service = api_client
    service.iniciar.side_effect = RuntimeError("Error interno")

    response = client.patch(f"/fabricaciones/{uuid4()}/inicio")

    assert response.status_code == 500
    assert response.json() == {
        "detail": "La operación no pudo completarse, intente nuevamente más tarde"
    }


def test_iniciar_rechaza_fabricante_no_asignado(api_client):
    client, service = api_client
    entity_id = uuid4()
    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE",
        "sub": "fab-2",
    }
    service.iniciar.side_effect = DomainError(
        "No tiene autorización para realizar esta operación",
        403,
    )

    response = client.patch(f"/fabricaciones/{entity_id}/inicio")

    assert response.status_code == 403
    service.iniciar.assert_awaited_once_with(
        str(entity_id),
        {"role": "FABRICANTE", "sub": "fab-2"},
    )


def test_formula_returns_current_formula(api_client):
    client, service = api_client

    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE"
    }

    entity_id = ID_ORDEN

    formula = {
        "referenciaProducto": "MAT-1",
        "insumos": [
            {
                "codigoMaterial": "MP-001",
                "descripcion": "Acero",
                "cantidadPorUnidad": 250.5,
                "unidadMedida": "g",
            }
        ],
    }

    service.formula.return_value = formula

    response = client.get(f"/fabricaciones/{entity_id}/formula")

    assert response.status_code == 200
    assert response.json() == formula
    service.formula.assert_awaited_once_with(entity_id)


def test_formula_returns_service_conflict_for_unavailable_formula(api_client):
    client, service = api_client
    app.dependency_overrides[current_user] = lambda: {
    "role": "FABRICANTE"
    }
    entity_id = ID_ORDEN
    service.formula.side_effect = DomainError("La fórmula está incompleta", 409)

    response = client.get(f"/fabricaciones/{entity_id}/formula")

    assert response.status_code == 409
    assert response.json() == {"detail": "La fórmula está incompleta"}


CIERRE_JSON = {"cantidadProducida": 3, "fechaCierre": "2026-10-20"}
MSG_ERROR_500 = "La operación no pudo completarse, intente nuevamente más tarde"


def make_cerrada(sincronizacion: EstadoSincronizacion) -> Fabricacion:
    entity = make_fabricacion(
        estado=EstadoFabricacion.CERRADA,
        sincronizacion=sincronizacion,
        formula_snapshot={"version": "2", "items": [{"codigo": "ACERO"}]},
    )
    entity.cantidad_producida = 3
    entity.fecha_cierre = date(2026, 10, 20)
    entity.closed_at = datetime(2026, 10, 20, 15, 0, tzinfo=UTC)
    return entity


def como_rol(role: str) -> None:
    app.dependency_overrides[current_user] = lambda: {"role": role, "sub": "usuario-1"}


def test_cerrar_sincronizada_devuelve_200_con_mensaje_de_exito(api_client):
    client, service = api_client
    como_rol("FABRICANTE")
    entity = make_cerrada(EstadoSincronizacion.SINCRONIZADO)
    service.cerrar.return_value = entity

    response = client.post(f"/fabricaciones/{entity.id}/cierre", json=CIERRE_JSON)

    assert response.status_code == 200
    assert response.json() == {
        **fabricacion_json(entity),
        "mensaje": (
            "Orden cerrada correctamente: inventario de producto terminado actualizado "
            "y materiales descontados"
        ),
        "id": "ORD-000123",
        "estado": "Cerrada",
        "sincronizacion": "Sincronizado",
        "cantidadProducida": 3,
        "fechaCierre": "2026-10-20",
        "fechaRegistro": "2026-10-20T15:00:00Z",
    }
    service.cerrar.assert_awaited_once()
    id_recibido, body = service.cerrar.await_args.args
    assert id_recibido == entity.id
    assert (body.cantidad_producida, body.fecha_cierre) == (3, "2026-10-20")


@pytest.mark.parametrize(
    "sincronizacion",
    [EstadoSincronizacion.NO_SINCRONIZADO, EstadoSincronizacion.PENDIENTE],
)
def test_cerrar_pendiente_de_sincronizacion_devuelve_200_con_otro_mensaje(
    api_client, sincronizacion
):
    client, service = api_client
    como_rol("FABRICANTE")
    service.cerrar.return_value = make_cerrada(sincronizacion)

    response = client.post(f"/fabricaciones/{ID_ORDEN}/cierre", json=CIERRE_JSON)

    assert response.status_code == 200
    assert response.json()["mensaje"] == (
        "Orden cerrada; pendiente de sincronización con Inventario"
    )
    assert response.json()["estado"] == "Cerrada"
    assert response.json()["sincronizacion"] == sincronizacion.value


def test_cerrar_sin_body_delega_la_validacion_al_servicio(api_client):
    client, service = api_client
    como_rol("FABRICANTE")
    service.cerrar.side_effect = DomainError("Faltan datos obligatorios", 422)

    response = client.post(f"/fabricaciones/{ID_ORDEN}/cierre")

    assert response.status_code == 422
    assert response.json() == {"detail": "Faltan datos obligatorios"}
    service.cerrar.assert_awaited_once_with(ID_ORDEN, None)


@pytest.mark.parametrize(
    ("status", "mensaje"),
    [
        (404, "No se encontró la orden"),
        (409, "No es posible cerrar la orden en su estado actual"),
        (422, "La cantidad producida debe ser igual a la cantidad de la orden"),
        (422, "La fecha de cierre no puede ser una fecha futura"),
    ],
)
def test_cerrar_propaga_los_errores_de_dominio(api_client, status, mensaje):
    client, service = api_client
    como_rol("FABRICANTE")
    service.cerrar.side_effect = DomainError(mensaje, status)

    response = client.post(f"/fabricaciones/{ID_ORDEN}/cierre", json=CIERRE_JSON)

    assert response.status_code == status
    assert response.json() == {"detail": mensaje}


def test_cerrar_id_con_otro_formato_se_responde_404_y_no_422(api_client):
    client, service = api_client
    como_rol("FABRICANTE")
    service.cerrar.side_effect = DomainError("No se encontró la orden", 404)

    response = client.post("/fabricaciones/999/cierre", json=CIERRE_JSON)

    assert response.status_code == 404
    service.cerrar.assert_awaited_once()


def test_cerrar_error_inesperado_devuelve_500(api_client):
    client, service = api_client
    como_rol("FABRICANTE")
    service.cerrar.side_effect = RuntimeError("boom")

    response = client.post(f"/fabricaciones/{ID_ORDEN}/cierre", json=CIERRE_JSON)

    assert response.status_code == 500
    assert response.json() == {"detail": MSG_ERROR_500}


@pytest.mark.parametrize("role", ["GERENTE_FABRICACION", "ENCARGADO_ENSAMBLAJE", "OTRO"])
def test_cerrar_solo_permite_el_rol_fabricante(api_client, role):
    client, service = api_client
    como_rol(role)

    response = client.post(f"/fabricaciones/{ID_ORDEN}/cierre", json=CIERRE_JSON)

    assert response.status_code == 403
    assert response.json() == {"detail": "No tiene autorización para realizar esta operación"}
    service.cerrar.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["cierre", "sincronizacion"])
def test_cierre_y_sincronizacion_sin_credenciales_devuelven_401(api_client, endpoint):
    client, service = api_client
    app.dependency_overrides.pop(current_user, None)

    response = client.post(f"/fabricaciones/{ID_ORDEN}/{endpoint}")

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}
    service.cerrar.assert_not_awaited()
    service.sincronizar.assert_not_awaited()


@pytest.mark.parametrize("endpoint", ["cierre", "sincronizacion"])
def test_cierre_y_sincronizacion_con_token_invalido_devuelven_401(api_client, endpoint):
    client, _ = api_client
    app.dependency_overrides.pop(current_user, None)

    response = client.post(
        f"/fabricaciones/{ID_ORDEN}/{endpoint}",
        headers={"Authorization": "Bearer token-invalido"},
    )

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}


@pytest.mark.parametrize(
    "role", ["ENCARGADO_ENSAMBLAJE", "GERENTE_FABRICACION", "FABRICANTE"]
)
def test_sincronizar_devuelve_200_para_los_tres_roles_autorizados(api_client, role):
    client, service = api_client
    como_rol(role)
    entity = make_cerrada(EstadoSincronizacion.SINCRONIZADO)
    service.sincronizar.return_value = entity

    response = client.post(f"/fabricaciones/{entity.id}/sincronizacion")

    assert response.status_code == 200
    assert response.json() == {
        **fabricacion_json(entity),
        "mensaje": "Orden sincronizada con Inventario",
        "id": "ORD-000123",
        "estado": "Cerrada",
        "sincronizacion": "Sincronizado",
        "cantidadProducida": 3,
        "fechaCierre": "2026-10-20",
        "fechaRegistro": "2026-10-20T15:00:00Z",
    }
    service.sincronizar.assert_awaited_once_with(entity.id)


@pytest.mark.parametrize(
    ("status", "mensaje"),
    [
        (404, "No se encontró la orden"),
        (409, "La orden no requiere sincronización"),
        (503, "El módulo de Inventario no está disponible por el momento"),
    ],
)
def test_sincronizar_propaga_los_errores_de_dominio(api_client, status, mensaje):
    client, service = api_client
    service.sincronizar.side_effect = DomainError(mensaje, status)

    response = client.post(f"/fabricaciones/{ID_ORDEN}/sincronizacion")

    assert response.status_code == status
    assert response.json() == {"detail": mensaje}


def test_sincronizar_error_inesperado_devuelve_500(api_client):
    client, service = api_client
    service.sincronizar.side_effect = RuntimeError("boom")

    response = client.post(f"/fabricaciones/{ID_ORDEN}/sincronizacion")

    assert response.status_code == 500
    assert response.json() == {"detail": MSG_ERROR_500}


def test_listar_conserva_page_como_alias_y_delega_filtros(api_client):
    client, service = api_client
    service.listar.return_value = {"items": [], "pagina": 2, "tamano": 20, "total": 0}

    response = client.get("/fabricaciones?page=2&estado=Validada&modo=urgencia")

    assert response.status_code == 200
    assert response.json() == {"items": [], "pagina": 2, "tamano": 20, "total": 0}
    service.listar.assert_awaited_once()
    pagina, filtros = service.listar.await_args.args
    assert pagina == 2 and filtros.estado == EstadoFabricacion.VALIDADA and filtros.urgencia


def test_listar_rejects_page_less_than_one(api_client):
    client, service = api_client

    response = client.get("/fabricaciones?page=0")

    assert response.status_code == 422
    service.listar.assert_not_called()


def test_listar_maps_service_domain_error(api_client):
    client, service = api_client
    service.listar.side_effect = DomainError("Filtro inválido", 400)

    response = client.get("/fabricaciones")

    assert response.status_code == 400
    assert response.json() == {"detail": "Filtro inválido"}


def test_detalle_returns_not_found_for_missing_fabricacion(api_client):
    client, service = api_client
    service.detalle.side_effect = DomainError("No se encontró la orden", 404)

    response = client.get(f"/fabricaciones/{ID_ORDEN}")

    assert response.status_code == 404
    assert response.json() == {"detail": "No se encontró la orden"}
    service.detalle.assert_called_once_with(ID_ORDEN, None)


def test_detalle_rechaza_identificador_invalido_con_mensaje_del_backlog(api_client):
    client, service = api_client

    response = client.get("/fabricaciones/no-es-un-id")

    assert response.status_code == 422
    assert response.json() == {"detail": "El identificador de la orden no tiene un formato válido"}
    service.detalle.assert_not_called()


def test_endpoint_enforces_role_permissions(api_client):
    client, service = api_client
    app.dependency_overrides[current_user] = lambda: {"role": "SIN_PERMISOS"}

    response = client.post(f"/fabricaciones/{ID_ORDEN}/sincronizacion")

    assert response.status_code == 403
    assert response.json() == {
        "detail": "No tiene autorización para realizar esta operación"
    }
    service.sincronizar.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("GET", "formula"),
        ("POST", "validacion"),
        ("PATCH", "inicio"),
    ],
)
def test_hu03_hu04_rechazan_acceso_sin_credenciales(
    api_client, method, endpoint
):
    client, service = api_client

    app.dependency_overrides.pop(current_user, None)

    response = client.request(
        method,
        f"/fabricaciones/{ID_ORDEN}/{endpoint}",
    )

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Acceso no autorizado"
    }

    service.formula.assert_not_awaited()
    service.validar.assert_not_awaited()
    service.iniciar.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("GET", "formula"),
        ("POST", "validacion"),
        ("PATCH", "inicio"),
    ],
)
def test_hu03_hu04_rechazan_token_invalido(
    api_client, method, endpoint
):
    client, service = api_client

    app.dependency_overrides.pop(current_user, None)

    response = client.request(
        method,
        f"/fabricaciones/{ID_ORDEN}/{endpoint}",
        headers={"Authorization": "Bearer token-invalido"},
    )

    assert response.status_code == 401
    assert response.json() == {
        "detail": "Acceso no autorizado"
    }

    service.formula.assert_not_awaited()
    service.validar.assert_not_awaited()
    service.iniciar.assert_not_awaited()


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("GET", "formula"),
        ("POST", "validacion"),
        ("PATCH", "inicio"),
    ],
)
def test_hu03_hu04_rechazan_rol_no_autorizado(
    api_client, method, endpoint
):
    client, service = api_client

    app.dependency_overrides[current_user] = lambda: {
        "role": "SIN_PERMISOS"
    }

    response = client.request(
        method,
        f"/fabricaciones/{ID_ORDEN}/{endpoint}",
    )

    assert response.status_code == 403
    assert response.json() == {
        "detail": "No tiene autorización para realizar esta operación"
    }

    service.formula.assert_not_awaited()
    service.validar.assert_not_awaited()
    service.iniciar.assert_not_awaited()
@pytest.mark.parametrize("fallo", [RuntimeError("error inesperado"), None])
def test_formula_devuelve_503_si_falla_o_devuelve_un_esquema_invalido(api_client, fallo):
    client, service = api_client
    service.formula.side_effect = fallo
    service.formula.return_value = {"insumos": []}

    respuesta = client.get(f"/fabricaciones/{ID_ORDEN}/formula")

    assert respuesta.status_code == 503
    assert respuesta.json() == {"detail": "El módulo de Materiales no está disponible por el momento"}


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer invalido"}])
def test_inicio_rechaza_credenciales_invalidas(api_client, headers):
    client, service = api_client
    app.dependency_overrides.pop(current_user, None)
    respuesta = client.patch(f"/fabricaciones/{ID_ORDEN}/inicio", headers=headers)
    assert (respuesta.status_code, respuesta.json()) == (401, {"detail": "Acceso no autorizado"})
    service.iniciar.assert_not_awaited()
