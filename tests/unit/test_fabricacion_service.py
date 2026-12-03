from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.application.schemas.fabricacion_schema import (
    CierreCreate,
    FabricacionCreate,
    FabricacionUpdate,
)
from app.application.services import fabricacion_service as service_module
from app.core.config import settings
from app.core.exceptions import DomainError
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)
from app.infrastructure.external.inventario_client import (
    InventarioClient,
    InventarioNoConfirmoError,
)
from app.infrastructure.external.materiales_client import MaterialesClient
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository

FORMULA = {
    "estado": "APROBADA",
    "version": "2",
    "items": [{"codigo": "ACERO", "cantidad": 100}],
}
FORMULA_MP = {
    "estado": "APROBADA",
    "version": "2",
    "items": [
        {"codigo": "MP-00001", "descripcion": "Acero", "cantidad": 2.5, "unidad": "g"},
        {"codigo": "MP-00002", "descripcion": "Grasa", "cantidad": 1, "unidad": "g"},
    ],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def make_fabricacion(
    estado: EstadoFabricacion = EstadoFabricacion.REGISTRADA,
    sincronizacion: EstadoSincronizacion = EstadoSincronizacion.PENDIENTE,
    formula_snapshot: dict | None = None,
    fabricante_id: str | None = None,
    especificaciones: dict | None = None,
    especificaciones_tecnicas: str | None = None,
    insumos_terceros: list[dict[str, object]] | None = None,
    observaciones: str | None = None,
) -> Fabricacion:
    return Fabricacion(
        referencia_material="MAT-1",
        tipo_producto=TipoProducto.CADENA,
        cantidad=3,
        estado=estado,
        sincronizacion=sincronizacion,
        formula_snapshot=formula_snapshot,
        fabricante_id=fabricante_id,
        especificaciones=especificaciones or {},
        especificaciones_tecnicas=especificaciones_tecnicas,
        insumos_terceros=insumos_terceros,
        observaciones=observaciones,
        id="ORD-000123",
    )


@pytest.fixture
def make_service(monkeypatch: pytest.MonkeyPatch):
    def factory(fabricacion: Fabricacion | None = None):
        repository = Mock(spec=FabricacionRepository)
        repository.get.return_value = fabricacion
        repository.save.side_effect = lambda entity: entity

        materiales = Mock(spec=MaterialesClient)
        materiales.obtener_material = AsyncMock()
        materiales.obtener_formula = AsyncMock()

        inventario = Mock(spec=InventarioClient)
        inventario.consultar_disponibilidad = AsyncMock()
        inventario.registrar_ingreso_fabricacion = AsyncMock()
        inventario.registrar_salida_fabricacion = AsyncMock(return_value=[])
        inventario.resolver_codigo_articulo_tercero = AsyncMock(return_value="AT-00001")

        monkeypatch.setattr(service_module, "FabricacionRepository", lambda _: repository)
        monkeypatch.setattr(service_module, "MaterialesClient", lambda: materiales)
        monkeypatch.setattr(service_module, "InventarioClient", lambda: inventario)

        return service_module.FabricacionService(Mock()), repository, materiales, inventario

    return factory


def datos_validos(**cambios) -> FabricacionCreate:
    base = {
        "tipoProducto": "Cadena",
        "referenciaProducto": "CAD-3/8-050",
        "cantidad": 20,
        "especificaciones": {"paso": "3/8", "calibre": "0.050"},
        "insumosTerceros": [{"tipo": "Motosierra", "cantidad": 20}],
        "observaciones": "texto",
    }
    base.update(cambios)
    return FabricacionCreate.model_validate(base)


def respuesta_http(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://materials/materiales/X")
    return httpx.HTTPStatusError("error", request=request, response=httpx.Response(status, request=request))


@pytest.mark.anyio
async def test_registrar_crea_y_guarda_una_orden_sin_suponer_formula_embebida(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = {
        "id": "CAD-3/8-050",
        "sku": "CAD-3/8-050",
        "estado": "ACTIVO",
    }

    result = await service.registrar(datos_validos())

    materiales.obtener_material.assert_awaited_once_with("CAD-3/8-050")
    repository.save.assert_called_once()
    saved = repository.save.call_args.args[0]
    assert result is saved
    assert saved.estado == EstadoFabricacion.REGISTRADA
    assert (saved.referencia_material, saved.tipo_producto, saved.cantidad) == (
        "CAD-3/8-050",
        TipoProducto.CADENA,
        20,
    )
    assert saved.especificaciones == {"paso": "3/8", "calibre": "0.050"}
    assert saved.insumos_terceros == [{"tipo": "Motosierra", "cantidad": 20}]
    assert saved.observaciones == "texto"
    assert saved.fabricante_id is None


@pytest.mark.anyio
async def test_registrar_persiste_fabricante_id_proporcionado_por_ruta(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = {
        "id": "CAD-3/8-050",
        "estado": "ACTIVO",
    }

    await service.registrar(datos_validos(), fabricante_id="fab-1")

    saved = repository.save.call_args.args[0]
    assert saved.fabricante_id == "fab-1"


@pytest.mark.anyio
async def test_registrar_sin_insumos_de_terceros_es_valido(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = {
        "id": "CAD-3/8-050",
        "estado": "ACTIVO",
    }

    await service.registrar(datos_validos(insumosTerceros=None, observaciones=None))

    assert repository.save.call_args.args[0].insumos_terceros == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "estado",
    ["BORRADOR", "EVALUANDO_PATENTE", "APROBADA", "RECHAZADA_POR_INFRACCION"],
)
async def test_registrar_no_interpreta_estado_de_formula_desde_material(
    make_service, estado
):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = {
        "id": "CAD-3/8-050",
        "estado": estado,
    }

    await service.registrar(datos_validos())

    repository.save.assert_called_once()
    materiales.obtener_formula.assert_not_awaited()


@pytest.mark.anyio
async def test_registrar_no_exige_formula_anidada_en_material(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = {"id": "CAD-3/8-050"}

    await service.registrar(datos_validos())

    repository.save.assert_called_once()
    materiales.obtener_formula.assert_not_awaited()


@pytest.mark.anyio
async def test_registrar_referencia_inexistente_devuelve_422(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.side_effect = respuesta_http(404)

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos())

    assert (error.value.status_code, error.value.message) == (
        422,
        "La referencia de producto no es válida",
    )
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_registrar_http_bloquea_referencia_sin_mapeo_a_id_de_material(
    make_service, monkeypatch
):
    service, repository, materiales, _ = make_service()
    monkeypatch.setattr(settings, "external_mode", "http")

    with pytest.raises(DomainError, match="si referenciaProducto es el ID") as error:
        await service.registrar(datos_validos())

    assert error.value.status_code == 503
    materiales.obtener_material.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "falla",
    [
        httpx.ConnectError("materials unavailable"),
        httpx.ReadTimeout("timeout"),
        respuesta_http(500),
        respuesta_http(503),
        ValueError("respuesta no es JSON"),
    ],
)
async def test_registrar_materiales_no_disponible_devuelve_503(make_service, falla):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.side_effect = falla

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos())

    assert (error.value.status_code, error.value.message) == (
        503,
        "El módulo de Materiales no está disponible por el momento",
    )
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_registrar_respuesta_de_materiales_inesperada_devuelve_503(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = ["no", "es", "un", "objeto"]

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos())

    assert error.value.status_code == 503
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("cambios", "status", "mensaje"),
    [
        ({"tipoProducto": "Motosierra"}, 422, "El tipo de producto no es válido"),
        ({"cantidad": 0}, 422, "La cantidad debe ser un número entero mayor que cero"),
        ({"especificaciones": {}}, 422, "Faltan las especificaciones técnicas"),
        ({"observaciones": "x" * 251}, 422, "Las observaciones no pueden superar 250 caracteres"),
    ],
)
async def test_registrar_no_consulta_materiales_si_el_formato_es_invalido(
    make_service, cambios, status, mensaje
):
    service, repository, materiales, _ = make_service()

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos(**cambios))

    assert (error.value.status_code, error.value.message) == (status, mensaje)
    materiales.obtener_material.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_registrar_desde_notificacion_no_exige_especificaciones(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_material.return_value = {
        "id": "CAD-3/8-050",
        "estado": "ACTIVO",
    }
    data = datos_validos(especificaciones=None)

    await service.registrar(data, desde_notificacion=True)

    assert repository.save.call_args.args[0].especificaciones == {}


@pytest.mark.anyio
async def test_validar_con_faltantes_devuelve_la_entidad_sin_cambiarla(make_service):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = {
        "items": [{
            "codigo": "ACERO",
            "descripcion": "Acero al carbono",
            "cantidad": 100,
            "unidad": "g",
        }]
    }

    inventario.consultar_disponibilidad.return_value = {
        "disponible": 200,
        "unidadMedida": "g",
    }

    result, faltantes = await service.validar(entity.id)

    assert result is entity
    assert faltantes == [{
        "codigoMaterial": "ACERO",
        "requerido": 300,
        "disponible": 200,
        "faltante": 100,
    }]

    assert entity.estado == EstadoFabricacion.REGISTRADA

    materiales.obtener_formula.assert_awaited_once_with("MAT-1")
    inventario.consultar_disponibilidad.assert_awaited_once_with("ACERO")
    repository.save.assert_not_called()
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()


@pytest.mark.anyio
async def test_validar_detecta_faltante_de_un_material_anterior(make_service):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = {
        "items": [
            {
                "codigo": "ACERO",
                "descripcion": "Acero",
                "cantidad": 100,
                "unidad": "g",
            },
            {
                "codigo": "MADERA",
                "descripcion": "Madera",
                "cantidad": 50,
                "unidad": "g",
            },
        ]
    }

    inventario.consultar_disponibilidad.side_effect = [
        {"disponible": 200, "unidadMedida": "g"},
        {"disponible": 150, "unidadMedida": "g"},
    ]

    result, faltantes = await service.validar(entity.id)

    assert result is entity
    assert faltantes == [{
        "codigoMaterial": "ACERO",
        "requerido": 300,
        "disponible": 200,
        "faltante": 100,
    }]
    assert entity.estado == EstadoFabricacion.REGISTRADA
    assert [
        call.args[0]
        for call in inventario.consultar_disponibilidad.await_args_list
    ] == ["ACERO", "MADERA"]
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_no_genera_faltantes_por_redondeo(make_service):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = {
        "items": [{
            "codigo": "ACERO",
            "descripcion": "Acero",
            "cantidad": 0.1,
            "unidad": "g",
        }]
    }

    inventario.consultar_disponibilidad.return_value = {
        "disponible": 0.3,
        "unidadMedida": "g",
    }

    result, faltantes = await service.validar(entity.id)

    assert result is entity
    assert faltantes == []
    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
async def test_validar_rechaza_cantidad_fuera_de_rango(make_service):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = {
        "items": [{
            "codigo": "ACERO",
            "descripcion": "Acero",
            "cantidad": 1e308,
            "unidad": "g",
        }]
    }

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)

    assert error.value.status_code == 409
    assert entity.estado == EstadoFabricacion.REGISTRADA

    inventario.consultar_disponibilidad.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_sin_faltantes_transiciona_y_guarda_como_validada(make_service):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = {
        "items": [{
            "codigo": "ACERO",
            "descripcion": "Acero al carbono",
            "cantidad": 100,
            "unidad": "g",
        }]
    }

    inventario.consultar_disponibilidad.return_value = {
        "disponible": 300,
        "unidadMedida": "g",
    }

    result, faltantes = await service.validar(entity.id)

    assert result is entity
    assert faltantes == []
    assert entity.estado == EstadoFabricacion.VALIDADA

    repository.save.assert_called_once_with(entity)
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()


@pytest.mark.anyio
async def test_modificar_actualiza_campos_en_orden_registrada(make_service):
    entity = make_fabricacion()
    service, repository, _, _ = make_service(entity)
    data = FabricacionUpdate(
        cantidad=5,
        especificaciones_tecnicas="Acero inoxidable",
        insumos_terceros=[{"nombre": "Tornillo", "cantidad": 4}],
        observaciones="Orden urgente",
    )

    result = service.modificar(entity.id, data)

    assert result is entity
    assert entity.cantidad == 5
    assert entity.especificaciones_tecnicas == "Acero inoxidable"
    assert entity.insumos_terceros == [{"nombre": "Tornillo", "cantidad": 4}]
    assert entity.observaciones == "Orden urgente"
    assert entity.estado == EstadoFabricacion.REGISTRADA
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("campo", "valor"),
    [
        ("cantidad", 5),
        ("especificaciones", {"paso": "3/8"}),
        ("especificaciones_tecnicas", "Acero inoxidable"),
        ("insumos_terceros", [{"nombre": "Tornillo", "cantidad": 4}]),
    ],
)
async def test_modificar_datos_productivos_reinicia_validacion(
    make_service, campo, valor
):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        especificaciones_tecnicas="Acero al carbono",
        insumos_terceros=[{"nombre": "Tuerca", "cantidad": 2}],
    )
    service, repository, _, _ = make_service(entity)

    result = service.modificar(
        entity.id,
        FabricacionUpdate(**{campo: valor}),
    )

    assert result is entity
    assert getattr(entity, campo) == valor
    assert entity.estado == EstadoFabricacion.REGISTRADA
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
async def test_modificar_solo_observaciones_conserva_validacion(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        observaciones="Anterior",
    )
    service, repository, _, _ = make_service(entity)

    result = service.modificar(
        entity.id,
        FabricacionUpdate(observaciones="Actualizada"),
    )

    assert result is entity
    assert entity.observaciones == "Actualizada"
    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
async def test_modificar_valor_productivo_igual_conserva_validacion(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        especificaciones_tecnicas="Acero inoxidable",
    )
    service, repository, _, _ = make_service(entity)

    service.modificar(
        entity.id,
        FabricacionUpdate(especificaciones_tecnicas="Acero inoxidable"),
    )

    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "estado",
    [EstadoFabricacion.EN_PROCESO, EstadoFabricacion.CERRADA],
)
async def test_modificar_rechaza_orden_fuera_de_estado_permitido(
    make_service, estado
):
    entity = make_fabricacion(estado=estado)
    service, repository, _, _ = make_service(entity)

    with pytest.raises(DomainError) as error:
        service.modificar(entity.id, FabricacionUpdate(cantidad=5))

    assert error.value.status_code == 409
    assert entity.estado == estado
    assert entity.cantidad == 3
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_modificar_orden_inexistente_devuelve_404(make_service):
    service, repository, _, _ = make_service()

    with pytest.raises(DomainError) as error:
        service.modificar("ORD-000124", FabricacionUpdate(cantidad=5))

    assert error.value.status_code == 404
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_falla_si_no_existe_la_fabricacion(make_service):
    service, repository, _, inventario = make_service()

    with pytest.raises(DomainError, match="No se encontró la orden") as error:
        await service.validar("ORD-000123")

    assert error.value.status_code == 404
    inventario.consultar_disponibilidad.assert_not_awaited()
    repository.save.assert_not_called()

@pytest.mark.anyio
async def test_validar_rechaza_orden_no_registrada(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA
    )

    service, repository, materiales, inventario = make_service(entity)

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)

    assert error.value.status_code == 409
    materiales.obtener_formula.assert_not_awaited()
    inventario.consultar_disponibilidad.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("formula", "status"),
    [
        ({}, 404),
        ({"items": []}, 409),
    ],
)
async def test_validar_se_detiene_si_formula_es_invalida(
    make_service, formula, status
):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = formula

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)

    assert error.value.status_code == status
    assert entity.estado == EstadoFabricacion.REGISTRADA

    inventario.consultar_disponibilidad.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_inventario_no_disponible(make_service):
    entity = make_fabricacion()

    service, repository, materiales, inventario = make_service(entity)

    materiales.obtener_formula.return_value = {
        "items": [{
            "codigo": "ACERO",
            "descripcion": "Acero",
            "cantidad": 100,
            "unidad": "g",
        }]
    }

    inventario.consultar_disponibilidad.side_effect = (
        httpx.ConnectError("Inventario no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)

    assert error.value.status_code == 503
    assert entity.estado == EstadoFabricacion.REGISTRADA
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_bloquea_insumo_tercero_sin_codigo_inventario(make_service):
    entity = make_fabricacion(insumos_terceros=[{"tipo": "Motosierra", "cantidad": 1}])
    service, repository, materiales, inventario = make_service(entity)

    with pytest.raises(DomainError, match="código de artículo en Inventario") as error:
        await service.validar(entity.id)

    assert error.value.status_code == 409
    materiales.obtener_formula.assert_not_awaited()
    inventario.consultar_disponibilidad.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_articulo_inexistente_en_inventario_devuelve_409(make_service):
    entity = make_fabricacion()
    service, repository, materiales, inventario = make_service(entity)
    materiales.obtener_formula.return_value = {
        "items": [{
            "codigo": "ACERO",
            "descripcion": "Acero",
            "cantidad": 100,
            "unidad": "g",
        }]
    }
    inventario.consultar_disponibilidad.side_effect = respuesta_http(404)

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)

    assert error.value.status_code == 409
    assert "ACERO" in error.value.message
    assert entity.estado == EstadoFabricacion.REGISTRADA
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_formula_json_invalido_devuelve_503(make_service):
    entity = make_fabricacion()

    service, repository, materiales, _ = make_service(entity)

    materiales.obtener_formula.side_effect = ValueError("JSON inválido")

    with pytest.raises(DomainError) as error:
        await service.formula(entity.id)

    assert error.value.status_code == 503
    assert error.value.message == (
        "El módulo de Materiales no está disponible por el momento"
    )

    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_obtiene_formula_aprobada_y_guarda_transicion(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        fabricante_id="fab-1",
    )
    service, repository, materiales, _ = make_service(entity)
    materiales.obtener_formula.return_value = FORMULA

    result = await service.iniciar(
        entity.id,
        {"role": "FABRICANTE", "sub": "fab-1"},
    )

    materiales.obtener_formula.assert_awaited_once_with("MAT-1")
    assert result is entity
    assert entity.estado == EstadoFabricacion.EN_PROCESO
    assert entity.formula_version == "2"
    assert entity.formula_snapshot == FORMULA
    assert entity.started_at is not None
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
async def test_iniciar_propaga_error_de_entidad_si_no_esta_validada(make_service):
    entity = make_fabricacion()
    service, repository, materiales, _ = make_service(entity)
    materiales.obtener_formula.return_value = FORMULA

    with pytest.raises(DomainError, match="Solo se pueden iniciar"):
        await service.iniciar(
            entity.id,
            {"role": "GERENTE_FABRICACION"},
        )

    assert entity.estado == EstadoFabricacion.REGISTRADA
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_rechaza_fabricante_no_asignado(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        fabricante_id="fab-asignado",
    )
    service, repository, materiales, _ = make_service(entity)

    with pytest.raises(DomainError) as error:
        await service.iniciar(
            entity.id,
            {"role": "FABRICANTE", "sub": "otro-fabricante"},
        )

    assert error.value.status_code == 403
    assert entity.estado == EstadoFabricacion.VALIDADA
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_gerente_puede_iniciar_orden_sin_fabricante_asignado(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
    )
    service, repository, materiales, _ = make_service(entity)
    materiales.obtener_formula.return_value = FORMULA

    result = await service.iniciar(
        entity.id,
        {"role": "GERENTE_FABRICACION", "sub": "gerente-1"},
    )

    assert result is entity
    assert entity.estado == EstadoFabricacion.EN_PROCESO
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
async def test_iniciar_fabricante_rechaza_orden_sin_asignacion(make_service):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, materiales, _ = make_service(entity)

    with pytest.raises(DomainError) as error:
        await service.iniciar(
            entity.id,
            {"role": "FABRICANTE", "sub": "fab-1"},
        )

    assert error.value.status_code == 403
    assert entity.estado == EstadoFabricacion.VALIDADA
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_orden_inexistente_devuelve_404(make_service):
    service, repository, materiales, _ = make_service()

    with pytest.raises(DomainError) as error:
        await service.iniciar(
            "ORD-000124",
            {"role": "GERENTE_FABRICACION"},
        )

    assert error.value.status_code == 404
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "estado",
    ["BORRADOR", "EVALUANDO_PATENTE", "RECHAZADA_POR_INFRACCION"],
)
async def test_iniciar_formula_no_aprobada_conserva_estado_validado(
    make_service, estado
):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, materiales, _ = make_service(entity)
    materiales.obtener_formula.return_value = {
        "estado": estado,
        "version": "2",
    }

    with pytest.raises(DomainError) as error:
        await service.iniciar(
            entity.id,
            {"role": "GERENTE_FABRICACION"},
        )

    assert error.value.status_code == 409
    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("error_kind", ["connection", "http"])
async def test_iniciar_materiales_no_disponible_conserva_estado_validado(
    make_service, error_kind
):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, materiales, _ = make_service(entity)
    if error_kind == "connection":
        materiales.obtener_formula.side_effect = httpx.ConnectError(
            "Servicio no disponible"
        )
    else:
        request = httpx.Request(
            "GET", "http://materiales/materiales/MAT-1"
        )
        response = httpx.Response(503, request=request)
        materiales.obtener_formula.side_effect = httpx.HTTPStatusError(
            "Servicio no disponible",
            request=request,
            response=response,
        )

    with pytest.raises(DomainError) as error:
        await service.iniciar(
            entity.id,
            {"role": "GERENTE_FABRICACION"},
        )

    assert error.value.status_code == 503
    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_materiales_404_no_se_trata_como_indisponibilidad(make_service):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, materiales, _ = make_service(entity)
    request = httpx.Request("GET", "http://materiales/materiales/MAT-1")
    response = httpx.Response(404, request=request)
    materiales.obtener_formula.side_effect = httpx.HTTPStatusError(
        "Material no encontrado",
        request=request,
        response=response,
    )

    with pytest.raises(DomainError) as error:
        await service.iniciar(
            entity.id,
            {"role": "GERENTE_FABRICACION"},
        )

    assert error.value.status_code == 404
    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_http_bloquea_si_no_hay_vinculo_a_id_formula(
    make_service, monkeypatch
):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, materiales, _ = make_service(entity)
    monkeypatch.setattr(settings, "external_mode", "http")

    with pytest.raises(DomainError, match="confirmar cómo se obtiene el ID de fórmula") as error:
        await service.iniciar(
            entity.id,
            {"role": "GERENTE_FABRICACION"},
        )

    assert error.value.status_code == 503
    assert entity.estado == EstadoFabricacion.VALIDADA
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_error_inesperado_no_cambia_estado(make_service):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, materiales, _ = make_service(entity)
    materiales.obtener_formula.side_effect = RuntimeError(
        "Error interno de Materiales"
    )

    with pytest.raises(RuntimeError, match="Error interno"):
        await service.iniciar(
            entity.id,
            {"role": "GERENTE_FABRICACION"},
        )

    assert entity.estado == EstadoFabricacion.VALIDADA
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_formula_devuelve_formula_vigente(make_service):
    entity = make_fabricacion()
    service, repository, materiales, _ = make_service(entity)

    materiales.obtener_formula.return_value = {
        "estado": "APROBADA",
        "version": "3",
        "items": [
            {
                "codigo": "MP-001",
                "descripcion": "Acero al carbono",
                "cantidad": 250.5,
                "unidad": "g",
            }
        ],
    }

    result = await service.formula(entity.id)

    assert result == {
        "referenciaProducto": "MAT-1",
        "insumos": [
            {
                "codigoMaterial": "MP-001",
                "descripcion": "Acero al carbono",
                "cantidadPorUnidad": 250.5,
                "unidadMedida": "g",
            }
        ],
    }

    materiales.obtener_formula.assert_awaited_once_with("MAT-1")
    repository.save.assert_not_called()
    assert entity.estado == EstadoFabricacion.REGISTRADA

@pytest.mark.anyio
async def test_formula_inexistente_devuelve_404(make_service):
    entity = make_fabricacion()
    service, _, materiales, _ = make_service(entity)

    materiales.obtener_formula.return_value = {}

    with pytest.raises(DomainError) as error:
        await service.formula(entity.id)

    assert error.value.status_code == 404
    assert error.value.message == (
        "No existe una fórmula para esa referencia"
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    "formula",
    [
        {"items": []},
        {"version": "2"},
        {"items": "incorrecto"},
        {"items": [None]},
        {"items": [{"codigo": "MP-001"}]},
        {"items": [{
            "codigo": "",
            "descripcion": "Acero",
            "cantidad": 250,
            "unidad": "g",
        }]},
        {"items": [{
            "codigo": "MP-001",
            "descripcion": "Acero",
            "cantidad": -250,
            "unidad": "g",
        }]},
        {"items": [{
            "codigo": "MP-001",
            "descripcion": "Acero",
            "cantidad": True,
            "unidad": "g",
        }]},
    ],
)
async def test_formula_incompleta_devuelve_409(make_service, formula):
    entity = make_fabricacion()
    service, _, materiales, _ = make_service(entity)

    materiales.obtener_formula.return_value = formula

    with pytest.raises(DomainError) as error:
        await service.formula(entity.id)

    assert error.value.status_code == 409
    assert error.value.message == "La fórmula está incompleta"


@pytest.mark.anyio
async def test_formula_materiales_no_disponible(make_service):
    entity = make_fabricacion()
    service, _, materiales, _ = make_service(entity)

    materiales.obtener_formula.side_effect = httpx.ConnectError(
        "Servicio no disponible"
    )

    with pytest.raises(DomainError) as error:
        await service.formula(entity.id)

    assert error.value.status_code == 503
    assert error.value.message == (
        "El módulo de Materiales no está disponible por el momento"
    )


@pytest.mark.anyio
async def test_formula_materiales_responde_404(make_service):
    entity = make_fabricacion()
    service, _, materiales, _ = make_service(entity)

    request = httpx.Request(
        "GET", "http://materiales/materiales/MAT-1"
    )

    response = httpx.Response(404, request=request)

    materiales.obtener_formula.side_effect = httpx.HTTPStatusError(
        "Fórmula no encontrada",
        request=request,
        response=response,
    )

    with pytest.raises(DomainError) as error:
        await service.formula(entity.id)

    assert error.value.status_code == 404
    assert error.value.message == (
        "No existe una fórmula para esa referencia"
    )


HOY = date(2026, 10, 20)
# Orden de 3 unidades con FORMULA_MP: MP-00001 -> 2.5 x 3 = 7.5 ; MP-00002 -> 1 x 3 = 3
LINEAS_SALIDA = [
    {"codigo": "MP-00001", "cantidad": 7.5},
    {"codigo": "MP-00002", "cantidad": 3},
]
FALLOS_INVENTARIO = [
    httpx.ConnectError("inventory unavailable"),
    httpx.ReadTimeout("timeout"),
    respuesta_http(429),
    respuesta_http(503),
    respuesta_http(400),
    InventarioNoConfirmoError("sin confirmar"),
]


@pytest.fixture
def hoy_fijo(monkeypatch):
    monkeypatch.setattr(service_module, "_hoy", lambda: HOY)


def cierre_body(**cambios) -> CierreCreate:
    base = {"cantidadProducida": 3, "fechaCierre": "2026-10-20"}
    base.update(cambios)
    return CierreCreate.model_validate(base)


def en_proceso(**kwargs) -> Fabricacion:
    kwargs.setdefault("formula_snapshot", FORMULA_MP)
    return make_fabricacion(estado=EstadoFabricacion.EN_PROCESO, **kwargs)


def make_cerrada(
    sincronizacion: EstadoSincronizacion = EstadoSincronizacion.NO_SINCRONIZADO,
    **kwargs,
) -> Fabricacion:
    kwargs.setdefault("formula_snapshot", FORMULA_MP)
    entity = make_fabricacion(
        estado=EstadoFabricacion.CERRADA, sincronizacion=sincronizacion, **kwargs
    )
    entity.cantidad_producida = 3
    entity.fecha_cierre = HOY
    entity.sync_attempts = 1
    return entity


# ------------------------------------------------------------------ cierre: 200


@pytest.mark.anyio
async def test_cerrar_registra_el_ingreso_y_descuenta_los_insumos(make_service, hoy_fijo):
    entity = en_proceso()
    service, repository, _, inventario = make_service(entity)

    result = await service.cerrar(entity.id, cierre_body())

    assert result is entity
    inventario.registrar_ingreso_fabricacion.assert_awaited_once_with(
        referencia_fabricacion="ORD-000123",
        codigo_producto="MAT-1",
        cantidad=3,
        fecha=HOY,
    )
    inventario.registrar_salida_fabricacion.assert_awaited_once_with(
        referencia_fabricacion="ORD-000123",
        fecha=HOY,
        lineas=LINEAS_SALIDA,
    )
    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert entity.cantidad_producida == 3
    assert entity.fecha_cierre == HOY
    assert entity.inventario_ingreso_confirmado is True
    assert entity.inventario_salida_pendiente == []
    assert entity.sync_attempts == 1
    assert entity.closed_at is not None
    assert repository.save.call_args.args[0] is entity


@pytest.mark.anyio
async def test_cerrar_suma_los_insumos_repetidos_de_la_formula(make_service, hoy_fijo):
    formula = {
        "items": [
            {"codigo": "MP-00001", "cantidad": 1},
            {"codigo": "MP-00001", "cantidad": 0.5},
        ]
    }
    entity = en_proceso(formula_snapshot=formula)
    service, _, _, inventario = make_service(entity)

    await service.cerrar(entity.id, cierre_body())

    llamada = inventario.registrar_salida_fabricacion.await_args.kwargs
    assert llamada["lineas"] == [{"codigo": "MP-00001", "cantidad": 4.5}]


@pytest.mark.anyio
async def test_cerrar_descuenta_tambien_los_insumos_de_terceros_declarados(
    make_service, hoy_fijo
):
    entity = en_proceso(insumos_terceros=[{"tipo": "Motosierra", "cantidad": 4}])
    service, _, _, inventario = make_service(entity)

    await service.cerrar(entity.id, cierre_body())

    inventario.resolver_codigo_articulo_tercero.assert_awaited_once_with("Motosierra")
    llamada = inventario.registrar_salida_fabricacion.await_args.kwargs
    # Lo declarado se descuenta tal cual (no se multiplica por la cantidad producida).
    assert llamada["lineas"] == [*LINEAS_SALIDA, {"codigo": "AT-00001", "cantidad": 4}]


@pytest.mark.anyio
async def test_cerrar_sin_insumos_que_descontar_solo_registra_el_ingreso(
    make_service, hoy_fijo
):
    entity = en_proceso(formula_snapshot=None)
    service, _, _, inventario = make_service(entity)

    await service.cerrar(entity.id, cierre_body())

    inventario.registrar_ingreso_fabricacion.assert_awaited_once()
    inventario.registrar_salida_fabricacion.assert_not_awaited()
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert entity.inventario_salida_pendiente == []


@pytest.mark.anyio
async def test_cerrar_persiste_el_cierre_antes_de_llamar_a_inventario(make_service, hoy_fijo):
    entity = en_proceso()
    service, repository, _, inventario = make_service(entity)
    estados_al_llamar = []

    async def espiar(**_):
        estados_al_llamar.append(
            (repository.save.call_count, entity.estado, entity.sincronizacion)
        )

    inventario.registrar_ingreso_fabricacion.side_effect = espiar

    await service.cerrar(entity.id, cierre_body())

    assert estados_al_llamar == [
        (1, EstadoFabricacion.CERRADA, EstadoSincronizacion.PENDIENTE)
    ]


# ------------------------------------------- cierre: Inventario no confirma -> 200


@pytest.mark.anyio
@pytest.mark.parametrize("fallo", FALLOS_INVENTARIO)
async def test_cerrar_si_el_ingreso_no_se_confirma_queda_no_sincronizada(
    make_service, hoy_fijo, fallo
):
    entity = en_proceso()
    service, repository, _, inventario = make_service(entity)
    inventario.registrar_ingreso_fabricacion.side_effect = fallo

    result = await service.cerrar(entity.id, cierre_body())

    assert result is entity
    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.cantidad_producida == 3
    assert entity.fecha_cierre == HOY
    assert entity.inventario_ingreso_confirmado is False
    assert entity.inventario_salida_pendiente is None
    inventario.registrar_salida_fabricacion.assert_not_awaited()
    repository.save.assert_called()


@pytest.mark.anyio
@pytest.mark.parametrize("fallo", FALLOS_INVENTARIO)
async def test_cerrar_si_falla_el_descuento_conserva_el_ingreso_ya_confirmado(
    make_service, hoy_fijo, fallo
):
    entity = en_proceso()
    service, _, _, inventario = make_service(entity)
    inventario.registrar_salida_fabricacion.side_effect = fallo

    await service.cerrar(entity.id, cierre_body())

    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.inventario_ingreso_confirmado is True
    assert entity.inventario_salida_pendiente == LINEAS_SALIDA


@pytest.mark.anyio
async def test_cerrar_con_lineas_rechazadas_deja_pendientes_solo_esas_lineas(
    make_service, hoy_fijo
):
    entity = en_proceso()
    service, _, _, inventario = make_service(entity)
    inventario.registrar_salida_fabricacion.return_value = [
        "MP-00002: existencias insuficientes"
    ]

    await service.cerrar(entity.id, cierre_body())

    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.inventario_salida_pendiente == [{"codigo": "MP-00002", "cantidad": 3}]


@pytest.mark.anyio
async def test_cerrar_con_rechazo_sin_codigo_en_el_mensaje_deja_todo_pendiente(
    make_service, hoy_fijo
):
    entity = en_proceso()
    service, _, _, inventario = make_service(entity)
    inventario.registrar_salida_fabricacion.return_value = ["línea 2 inválida"]

    await service.cerrar(entity.id, cierre_body())

    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.inventario_salida_pendiente == LINEAS_SALIDA


@pytest.mark.anyio
async def test_cerrar_envia_las_lineas_en_lotes_de_50_y_no_repite_los_confirmados(
    make_service, hoy_fijo
):
    formula = {"items": [{"codigo": f"MP-{n:05d}", "cantidad": 1} for n in range(1, 121)]}
    entity = en_proceso(formula_snapshot=formula)
    service, _, _, inventario = make_service(entity)
    inventario.registrar_salida_fabricacion.side_effect = [[], httpx.ConnectError("caído")]

    await service.cerrar(entity.id, cierre_body())

    tamanos = [
        len(llamada.kwargs["lineas"])
        for llamada in inventario.registrar_salida_fabricacion.await_args_list
    ]
    assert tamanos == [50, 50]  # el tercer lote no se intenta tras el fallo
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    # Quedan pendientes el lote que falló y el que no se envió; el primero ya se confirmó.
    assert [linea["codigo"] for linea in entity.inventario_salida_pendiente] == [
        f"MP-{n:05d}" for n in range(51, 121)
    ]


@pytest.mark.anyio
async def test_cerrar_si_no_se_identifica_el_insumo_de_terceros_queda_no_sincronizada(
    make_service, hoy_fijo
):
    entity = en_proceso(insumos_terceros=[{"tipo": "Desconocido", "cantidad": 1}])
    service, _, _, inventario = make_service(entity)
    inventario.resolver_codigo_articulo_tercero.side_effect = InventarioNoConfirmoError("?")

    await service.cerrar(entity.id, cierre_body())

    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.inventario_ingreso_confirmado is True
    assert entity.inventario_salida_pendiente is None
    inventario.registrar_salida_fabricacion.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "item",
    [
        {"codigo": 5, "cantidad": 1},
        {"codigo": "MP-00001", "cantidad": True},
        {"codigo": "MP-00001", "cantidad": "2"},
        {"cantidad": 1},
        "texto",
    ],
)
async def test_cerrar_con_formula_invalida_queda_no_sincronizada(make_service, hoy_fijo, item):
    entity = en_proceso(formula_snapshot={"items": [item]})
    service, _, _, inventario = make_service(entity)

    await service.cerrar(entity.id, cierre_body())

    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    inventario.registrar_salida_fabricacion.assert_not_awaited()


@pytest.mark.anyio
async def test_cerrar_error_inesperado_se_propaga_sin_perder_el_cierre(make_service, hoy_fijo):
    entity = en_proceso()
    service, repository, _, inventario = make_service(entity)
    inventario.registrar_ingreso_fabricacion.side_effect = RuntimeError("unexpected failure")

    with pytest.raises(RuntimeError, match="unexpected failure"):
        await service.cerrar(entity.id, cierre_body())

    assert repository.save.call_count == 1
    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.PENDIENTE
    assert entity.cantidad_producida == 3


# ---------------------------------------------------------- cierre: 404 / 409 / 422


@pytest.mark.anyio
async def test_cerrar_orden_inexistente_devuelve_404(make_service, hoy_fijo):
    service, repository, _, inventario = make_service(None)

    with pytest.raises(DomainError) as error:
        await service.cerrar("ORD-000999", cierre_body())

    assert (error.value.status_code, error.value.message) == (404, "No se encontró la orden")
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "estado",
    [EstadoFabricacion.REGISTRADA, EstadoFabricacion.VALIDADA, EstadoFabricacion.CERRADA],
)
async def test_cerrar_orden_que_no_esta_en_proceso_devuelve_409(make_service, hoy_fijo, estado):
    entity = make_fabricacion(estado=estado)
    service, repository, _, inventario = make_service(entity)

    with pytest.raises(DomainError) as error:
        await service.cerrar(entity.id, cierre_body())

    assert (error.value.status_code, error.value.message) == (
        409,
        "No es posible cerrar la orden en su estado actual",
    )
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_cerrar_valida_el_estado_antes_que_los_datos(make_service, hoy_fijo):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, _, _, _ = make_service(entity)

    with pytest.raises(DomainError) as error:
        await service.cerrar(entity.id, None)

    assert error.value.status_code == 409


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "mensaje"),
    [
        (None, "Faltan datos obligatorios"),
        ({}, "Faltan datos obligatorios"),
        ({"fechaCierre": "2026-10-20"}, "Faltan datos obligatorios"),
        ({"cantidadProducida": 3}, "Faltan datos obligatorios"),
        (
            {"cantidadProducida": 0, "fechaCierre": "2026-10-20"},
            "La cantidad producida debe ser un número entero mayor que cero",
        ),
        (
            {"cantidadProducida": "3", "fechaCierre": "2026-10-20"},
            "La cantidad producida debe ser un número entero mayor que cero",
        ),
        (
            {"cantidadProducida": 2, "fechaCierre": "2026-10-20"},
            "La cantidad producida debe ser igual a la cantidad de la orden",
        ),
        (
            {"cantidadProducida": 4, "fechaCierre": "2026-10-20"},
            "La cantidad producida debe ser igual a la cantidad de la orden",
        ),
        (
            {"cantidadProducida": 3, "fechaCierre": "2026-10-21"},
            "La fecha de cierre no puede ser una fecha futura",
        ),
    ],
)
async def test_cerrar_datos_invalidos_devuelven_422_y_no_tocan_la_orden(
    make_service, hoy_fijo, body, mensaje
):
    entity = en_proceso()
    service, repository, _, inventario = make_service(entity)
    data = None if body is None else CierreCreate.model_validate(body)

    with pytest.raises(DomainError) as error:
        await service.cerrar(entity.id, data)

    assert (error.value.status_code, error.value.message) == (422, mensaje)
    assert entity.estado == EstadoFabricacion.EN_PROCESO
    assert entity.cantidad_producida is None
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    inventario.registrar_salida_fabricacion.assert_not_awaited()
    repository.save.assert_not_called()


def test_hoy_usa_la_zona_horaria_de_negocio(monkeypatch):
    monkeypatch.setattr(settings, "utc_offset_hours", -5)

    assert service_module._hoy() == datetime.now(timezone(timedelta(hours=-5))).date()


# ------------------------------------------------------------------- sincronización


@pytest.mark.anyio
@pytest.mark.parametrize(
    "estado_inicial",
    [EstadoSincronizacion.NO_SINCRONIZADO, EstadoSincronizacion.PENDIENTE],
)
async def test_sincronizar_reenvia_todo_lo_que_no_se_habia_confirmado(
    make_service, estado_inicial
):
    entity = make_cerrada(estado_inicial)
    service, repository, _, inventario = make_service(entity)

    result = await service.sincronizar(entity.id)

    assert result is entity
    inventario.registrar_ingreso_fabricacion.assert_awaited_once_with(
        referencia_fabricacion="ORD-000123",
        codigo_producto="MAT-1",
        cantidad=3,
        fecha=HOY,
    )
    inventario.registrar_salida_fabricacion.assert_awaited_once_with(
        referencia_fabricacion="ORD-000123", fecha=HOY, lineas=LINEAS_SALIDA
    )
    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert entity.sync_attempts == 2
    repository.save.assert_called()


@pytest.mark.anyio
async def test_sincronizar_no_duplica_lo_que_inventario_ya_confirmo(make_service):
    entity = make_cerrada()
    entity.inventario_ingreso_confirmado = True
    entity.inventario_salida_pendiente = [{"codigo": "MP-00002", "cantidad": 3}]
    service, _, _, inventario = make_service(entity)

    await service.sincronizar(entity.id)

    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    inventario.registrar_salida_fabricacion.assert_awaited_once_with(
        referencia_fabricacion="ORD-000123",
        fecha=HOY,
        lineas=[{"codigo": "MP-00002", "cantidad": 3}],
    )
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert entity.inventario_salida_pendiente == []


@pytest.mark.anyio
async def test_sincronizar_con_todo_confirmado_no_vuelve_a_llamar_a_inventario(make_service):
    entity = make_cerrada(EstadoSincronizacion.PENDIENTE)
    entity.inventario_ingreso_confirmado = True
    entity.inventario_salida_pendiente = []
    service, _, _, inventario = make_service(entity)

    await service.sincronizar(entity.id)

    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    inventario.registrar_salida_fabricacion.assert_not_awaited()
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO


@pytest.mark.anyio
async def test_sincronizar_orden_inexistente_devuelve_404(make_service):
    service, repository, _, inventario = make_service(None)

    with pytest.raises(DomainError) as error:
        await service.sincronizar("ORD-000999")

    assert (error.value.status_code, error.value.message) == (404, "No se encontró la orden")
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_sincronizar_rechaza_orden_que_no_necesita_sincronizacion(make_service):
    entity = make_cerrada(EstadoSincronizacion.SINCRONIZADO)
    service, repository, _, inventario = make_service(entity)

    with pytest.raises(DomainError, match="no requiere sincronización") as error:
        await service.sincronizar(entity.id)

    assert error.value.status_code == 409
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_sincronizar_rechaza_orden_que_aun_no_esta_cerrada(make_service):
    entity = en_proceso()
    service, repository, _, inventario = make_service(entity)

    with pytest.raises(DomainError, match="aún no ha sido cerrada") as error:
        await service.sincronizar(entity.id)

    assert error.value.status_code == 409
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_sincronizar_rechaza_orden_sin_datos_de_cierre(make_service):
    entity = make_cerrada()
    entity.cantidad_producida = None
    service, _, _, inventario = make_service(entity)

    with pytest.raises(DomainError, match="datos de cierre") as error:
        await service.sincronizar(entity.id)

    assert error.value.status_code == 409
    inventario.registrar_ingreso_fabricacion.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("fallo", FALLOS_INVENTARIO)
async def test_sincronizar_si_inventario_no_responde_devuelve_503_y_conserva_el_cierre(
    make_service, fallo
):
    entity = make_cerrada()
    service, repository, _, inventario = make_service(entity)
    inventario.registrar_ingreso_fabricacion.side_effect = fallo

    with pytest.raises(DomainError) as error:
        await service.sincronizar(entity.id)

    assert (error.value.status_code, error.value.message) == (
        503,
        "El módulo de Inventario no está disponible por el momento",
    )
    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.cantidad_producida == 3
    assert entity.sync_attempts == 2
    repository.save.assert_called()


@pytest.mark.anyio
async def test_sincronizar_con_descuento_rechazado_devuelve_503_y_conserva_el_progreso(
    make_service,
):
    entity = make_cerrada()
    service, _, _, inventario = make_service(entity)
    inventario.registrar_salida_fabricacion.return_value = ["MP-00001: sin existencias"]

    with pytest.raises(DomainError) as error:
        await service.sincronizar(entity.id)

    assert error.value.status_code == 503
    assert entity.inventario_ingreso_confirmado is True
    assert entity.inventario_salida_pendiente == [{"codigo": "MP-00001", "cantidad": 7.5}]


def test_obtener_devuelve_entidad_existente(make_service):
    entity = make_fabricacion()
    service, repository, _, _ = make_service(entity)

    assert service.obtener(entity.id) is entity
    repository.get.assert_called_once_with(entity.id)


def test_obtener_falla_si_no_existe_la_fabricacion(make_service):
    service, _, _, _ = make_service()

    with pytest.raises(DomainError, match="Fabricación no encontrada") as error:
        service.obtener("ORD-000123")

    assert error.value.status_code == 404


def test_listar_calcula_offset_de_pagina_y_devuelve_resultados(make_service):
    first = make_fabricacion()
    second = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repository, _, _ = make_service()
    repository.list.return_value = [first, second]

    result = service.listar(page=3, estado="Validada")

    assert result == [first, second]
    repository.list.assert_called_once_with(40, 20, "Validada")
