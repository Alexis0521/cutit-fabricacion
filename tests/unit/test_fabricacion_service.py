from contextlib import nullcontext
from datetime import date
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.application.schemas.fabricacion_schema import (
    ConsultaFabricaciones,
    FabricacionCierre,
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
from app.infrastructure.external.inventario_client import InventarioClient
from app.infrastructure.external.materiales_client import MaterialesClient
from app.infrastructure.repositories.fabricacion_repository import FabricacionRepository

FORMULA = {
    "estado": "APROBADA",
    "version": "2",
    "items": [{"codigo": "ACERO", "descripcion": "Acero", "cantidad": 100, "unidad": "g"}],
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
        tipo_producto=TipoProducto.CUCHILLA,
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
        repository.bloquear_demanda.return_value = nullcontext()
        repository.save.side_effect = lambda entity: entity

        materiales = Mock(spec=MaterialesClient)
        materiales.obtener_material = AsyncMock()
        materiales.obtener_formula = AsyncMock(return_value=FORMULA)
        materiales.buscar_formulas = AsyncMock()

        inventario = Mock(spec=InventarioClient)
        inventario.consultar_disponibilidad = AsyncMock()
        inventario.ingresar = AsyncMock(return_value=True)
        inventario.descontar = AsyncMock(return_value=([], []))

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

    materiales.obtener_material.assert_not_awaited()
    materiales.obtener_formula.assert_not_awaited()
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
    service, repository, _, inventario = make_service()
    inventario.consultar_disponibilidad.side_effect = respuesta_http(404)

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos())

    assert (error.value.status_code, error.value.message) == (
        422,
        "La referencia de producto no es válida",
    )
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_registrar_http_bloquea_referencia_sin_vinculo_confirmado(
    make_service, monkeypatch
):
    service, repository, materiales, _ = make_service(make_fabricacion())
    repository.get.return_value.referencia_material = "CU-1"
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_nombre_formula_es_referencia", False)
    materiales.buscar_formulas.return_value = [{"formulaId": "form-001", "nombre": "CU-1"}]

    with pytest.raises(DomainError, match="No se pudo confirmar") as error:
        await service.formula("ORD-000123")

    assert error.value.status_code == 409
    materiales.buscar_formulas.assert_awaited_once_with("CU-1")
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
    materiales.obtener_formula.side_effect = falla

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos(tipoProducto="Cuchilla", formulaId="form-001"))

    assert (error.value.status_code, error.value.message) == (
        503,
        "El módulo de Materiales no está disponible por el momento",
    )
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_registrar_respuesta_de_materiales_inesperada_devuelve_503(make_service):
    service, repository, materiales, _ = make_service()
    materiales.obtener_formula.return_value = ["no", "es", "un", "objeto"]

    with pytest.raises(DomainError) as error:
        await service.registrar(datos_validos(tipoProducto="Cuchilla", formulaId="form-001"))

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
    inventario.descontar.assert_not_awaited()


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
    inventario.descontar.assert_not_awaited()


@pytest.mark.anyio
async def test_modificar_actualiza_campos_en_orden_registrada(make_service):
    entity = make_fabricacion()
    service, repository, _, _ = make_service(entity)
    data = FabricacionUpdate(
        cantidad=5,
        especificaciones_tecnicas="Acero inoxidable",
        insumos_terceros=[{"tipo": "Kit complementario", "cantidad": 4}],
        observaciones="Orden urgente",
    )

    result = service.modificar(entity.id, data)

    assert result is entity
    assert entity.cantidad == 5
    assert entity.especificaciones_tecnicas == "Acero inoxidable"
    assert entity.insumos_terceros == [{"tipo": "Kit complementario", "cantidad": 4}]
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
        ("insumos_terceros", [{"tipo": "Kit complementario", "cantidad": 4}]),
    ],
)
async def test_modificar_datos_productivos_reinicia_validacion(
    make_service, campo, valor
):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        especificaciones_tecnicas="Acero al carbono",
        insumos_terceros=[{"tipo": "Motosierra", "cantidad": 2}],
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

    assert (error.value.status_code, error.value.message) == (
        409, "La orden ya inició su producción y no puede modificarse",
    )
    assert entity.estado == estado
    assert entity.cantidad == 3
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_modificar_orden_inexistente_devuelve_404(make_service):
    service, repository, _, _ = make_service()

    with pytest.raises(DomainError) as error:
        service.modificar("ORD-000124", FabricacionUpdate(cantidad=5))

    assert (error.value.status_code, error.value.message) == (404, "No se encontró la orden")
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
@pytest.mark.parametrize("falla_http", [False, True])
async def test_validar_inventario_no_disponible(make_service, falla_http):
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
        respuesta_http(500) if falla_http else httpx.ConnectError("Inventario no disponible")
    )

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)

    assert error.value.status_code == 503
    assert entity.estado == EstadoFabricacion.REGISTRADA
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_validar_bloquea_insumo_tercero_sin_codigo_inventario(make_service, monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "inventario_tercero_por_tipo", {})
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
        formula_snapshot=FORMULA,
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
    assert entity.formula_snapshot["items"] == FORMULA["items"]
    assert entity.formula_snapshot["planConsumo"][0]["cantidad"] == "300"
    assert entity.started_at is not None
    repository.save.assert_called_once_with(entity)


@pytest.mark.anyio
async def test_iniciar_propaga_error_de_entidad_si_no_esta_validada(make_service):
    entity = make_fabricacion()
    service, repository, materiales, _ = make_service(entity)
    materiales.obtener_formula.return_value = FORMULA

    with pytest.raises(DomainError, match="No es posible iniciar la producción"):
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
    assert error.value.message == "No tiene autorización para realizar esta operación"
    assert entity.estado == EstadoFabricacion.VALIDADA
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
async def test_iniciar_gerente_puede_iniciar_orden_sin_fabricante_asignado(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.VALIDADA,
        formula_snapshot=FORMULA,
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
    if estado == "RECHAZADA_POR_INFRACCION":
        assert error.value.message == (
            "La fórmula de la referencia fue rechazada por infracción de patente y no puede fabricarse"
        )
    else:
        assert error.value.message == "La fórmula de la referencia aún no está aprobada"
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
@pytest.mark.parametrize("nombres", [["CAD-001 parcial"], ["CAD-001", "cad-001"]])
async def test_iniciar_http_bloquea_formula_ambigua_o_parcial(
    make_service, monkeypatch, nombres
):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    entity.referencia_material = "CAD-001"
    service, repository, materiales, _ = make_service(entity)
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_nombre_formula_es_referencia", True)
    materiales.buscar_formulas.return_value = [
        {"formulaId": f"form-{i:03d}", "nombre": nombre}
        for i, nombre in enumerate(nombres, start=1)
    ]

    with pytest.raises(DomainError, match="No se pudo confirmar") as error:
        await service.iniciar(entity.id, {"role": "GERENTE_FABRICACION"})

    assert error.value.status_code == 409
    assert entity.estado == EstadoFabricacion.VALIDADA
    materiales.obtener_formula.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("referencia", ["mat-001", "CAD-INEXISTENTE"])
async def test_registrar_http_rechaza_material_id_y_busqueda_vacia(
    make_service, monkeypatch, referencia
):
    service, repository, materiales, _ = make_service(make_fabricacion())
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_nombre_formula_es_referencia", True)
    repository.get.return_value.referencia_material = referencia
    materiales.buscar_formulas.return_value = []

    with pytest.raises(DomainError) as error:
        await service.formula("ORD-000123")

    assert error.value.status_code == 404
    if referencia == "mat-001":
        materiales.buscar_formulas.assert_not_awaited()
    materiales.obtener_material.assert_not_awaited()
    repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("estado", ["APROBADA", "DESCONTINUADA"])
async def test_http_mapea_detalle_y_solo_inicia_si_esta_aprobada(
    make_service, monkeypatch, estado
):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    entity.referencia_material = "CAD-3/8-050"
    service, repository, materiales, inventario = make_service(entity)
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_nombre_formula_es_referencia", True)
    materiales.buscar_formulas.return_value = [
        {"formulaId": "form-001", "nombre": "CAD-3/8-050 variante"},
        {"formulaId": "form-002", "nombre": "CAD-3/8-050"},
    ]
    materiales.obtener_formula.return_value = {
        "formulaId": "form-002",
        "nombre": "CAD-3/8-050",
        "estado": estado,
        "version": 2,
        "componentes": [
            {
                "sku": "MP-00001",
                "nombre": "Acero",
                "cantidad": 1.5,
                "unidadMedida": "g",
            },
        ],
    }

    assert await service.formula(entity.id) == {
        "referenciaProducto": "CAD-3/8-050",
        "insumos": [
            {
                "codigoMaterial": "MP-00001",
                "descripcion": "Acero",
                "cantidadPorUnidad": 1.5,
                "unidadMedida": "g",
            },
        ],
    }
    materiales.obtener_formula.assert_awaited_once_with("form-002")
    if estado == "APROBADA":
        entity.estado = EstadoFabricacion.REGISTRADA
        inventario.consultar_disponibilidad.return_value = {
            "tipo": "MATERIA_PRIMA", "unidadMedida": "g", "disponible": 10,
        }
        await service.validar(entity.id)
        await service.iniciar(entity.id, {"role": "GERENTE_FABRICACION"})
        assert entity.estado == EstadoFabricacion.EN_PROCESO
        assert entity.formula_snapshot["items"][0]["codigo"] == "MP-00001"
        assert entity.formula_version == "2"
    else:
        with pytest.raises(DomainError) as error:
            await service.iniciar(entity.id, {"role": "GERENTE_FABRICACION"})
        assert error.value.status_code == 409
        assert entity.estado == EstadoFabricacion.VALIDADA
        repository.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("id_detalle", ["form-002", "form-003"])
async def test_http_confirma_mapeo_configurado_en_el_detalle(make_service, monkeypatch, id_detalle):
    service, repository, materiales, _ = make_service(make_fabricacion())
    repository.get.return_value.referencia_material = "CAD-3/8-050"
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_formula_por_referencia", {"CAD-3/8-050": "form-002"})
    materiales.buscar_formulas.side_effect = respuesta_http(400)
    materiales.obtener_formula.return_value = {
        "formulaId": id_detalle,
        "nombre": "Mezcla de corte",
        "estado": "APROBADA",
        "version": 1,
        "componentes": [{"sku": "MP-00001", "nombre": "Acero", "cantidad": 1, "unidadMedida": "g"}],
    }

    if id_detalle == "form-002":
        await service.formula("ORD-000123")
        repository.save.assert_not_called()
    else:
        with pytest.raises(DomainError, match="No se pudo confirmar"):
            await service.formula("ORD-000123")
        repository.save.assert_not_called()

    materiales.buscar_formulas.assert_awaited_once_with("CAD-3/8-050")
    materiales.obtener_formula.assert_awaited_once_with("form-002")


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


DATOS_CIERRE = FabricacionCierre(cantidadProducida=3, fechaCierre="2026-01-02")
FORMULA_CIERRE = {
    "items": [{"codigo": "MP-00001", "descripcion": "Acero", "cantidad": 1.5, "unidad": "g"}]
}


@pytest.mark.anyio
async def test_cierre_parcial_reintenta_solo_la_linea_rechazada(make_service, monkeypatch):
    monkeypatch.setattr(service_module, "_hoy_inventario", lambda: date(2026, 1, 2))
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", {"MAT-1": "PT-00001"})
    monkeypatch.setattr(settings, "inventario_tercero_por_tipo", {"Motosierra": "AT-00001"})
    entity = make_fabricacion(
        estado=EstadoFabricacion.EN_PROCESO,
        formula_snapshot=FORMULA_CIERRE,
        insumos_terceros=[{"tipo": "Motosierra", "cantidad": 2}],
    )
    entity.modo_produccion = "http"
    service, repository, materiales, inventario = make_service(entity)
    inventario.consultar_disponibilidad.side_effect = [
        {"tipo": "PRODUCTO_TERMINADO"}, {"tipo": "MATERIA_PRIMA", "unidadMedida": "g"},
        {"tipo": "ARTICULO_TERCEROS"},
    ]
    materia = {"codigo": "MP-00001", "cantidad": "4.5"}
    tercero = {"codigo": "AT-00001", "cantidad": "2"}
    inventario.descontar.side_effect = [([tercero], ["Línea 2: sin stock"]), ([], [])]
    fecha = date(2026, 1, 2)

    await service.cerrar(entity.id, DATOS_CIERRE)

    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert entity.ingreso_inventario["estado"] == "confirmado"
    assert entity.salida_inventario["lineas"] == [tercero]
    ref_lote = entity.salida_inventario["referenciaLote"]
    inventario.descontar.assert_awaited_once_with(ref_lote, fecha, [materia, tercero])
    materiales.obtener_formula.assert_not_awaited()
    assert repository.save_cierre.call_count >= 5

    with pytest.raises(DomainError) as error:
        await service.cerrar(entity.id, DATOS_CIERRE)
    assert error.value.status_code == 409

    await service.sincronizar(entity.id)
    inventario.ingresar.assert_awaited_once_with(entity.ingreso_inventario["referencia"], fecha, "PT-00001", 3)
    inventario.descontar.assert_awaited_with(ref_lote, fecha, [tercero])
    assert entity.salida_inventario["confirmadas"] == [materia, tercero]
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO


@pytest.mark.anyio
@pytest.mark.parametrize("operacion", ["ingresar", "descontar"])
async def test_resultado_incierto_impide_reenvio(make_service, operacion):
    entity = make_fabricacion(estado=EstadoFabricacion.EN_PROCESO, formula_snapshot=FORMULA_CIERRE)
    service, _, _, inventario = make_service(entity)
    movimiento = getattr(inventario, operacion)
    movimiento.side_effect = httpx.ReadTimeout("respuesta perdida")

    await service.cerrar(entity.id, DATOS_CIERRE)

    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    with pytest.raises(DomainError) as error:
        await service.sincronizar(entity.id)
    assert error.value.status_code == 503
    assert movimiento.await_count == 1


@pytest.mark.anyio
async def test_fallo_antes_del_envio_permite_reintento(make_service):
    entity = make_fabricacion(estado=EstadoFabricacion.EN_PROCESO, formula_snapshot=FORMULA_CIERRE)
    service, _, _, inventario = make_service(entity)
    inventario.ingresar.side_effect = [httpx.ConnectError("sin conexión"), True]
    await service.cerrar(entity.id, DATOS_CIERRE)
    assert entity.estado == EstadoFabricacion.CERRADA
    inventario.descontar.assert_not_awaited()
    await service.sincronizar(entity.id)
    assert entity.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert inventario.ingresar.await_count == 2
    inventario.descontar.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(("cantidad", "fecha"), [
    (None, "2026-01-02"), (True, "2026-01-02"), (3.0, "2026-01-02"), (2, "2026-01-02"),
    (4, "2026-01-02"), (3, None), (3, "2026-02-30"), (3, "2999-01-02"),
])
async def test_cierre_rechaza_datos_invalidos(make_service, cantidad, fecha):
    entity = make_fabricacion(estado=EstadoFabricacion.EN_PROCESO, formula_snapshot=FORMULA_CIERRE)
    service, repository, _, inventario = make_service(entity)
    with pytest.raises(DomainError) as error:
        await service.cerrar(entity.id, FabricacionCierre(cantidadProducida=cantidad, fechaCierre=fecha))
    assert error.value.status_code == 422
    assert entity.estado == EstadoFabricacion.EN_PROCESO
    repository.save_cierre.assert_not_called()
    inventario.ingresar.assert_not_awaited()


@pytest.mark.anyio
async def test_cierre_sin_mapeo_tercero_es_irreversible_y_queda_pendiente(make_service, monkeypatch):
    monkeypatch.setattr(service_module, "_hoy_inventario", lambda: date(2026, 1, 2))
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "inventario_tercero_por_tipo", {})
    entity = make_fabricacion(
        estado=EstadoFabricacion.EN_PROCESO, formula_snapshot=FORMULA_CIERRE,
        insumos_terceros=[{"tipo": "Motosierra", "cantidad": 1}],
    )
    entity.modo_produccion = "http"
    service, _, _, inventario = make_service(entity)
    inventario.consultar_disponibilidad.return_value = {"tipo": "PRODUCTO_TERMINADO"}
    await service.cerrar(entity.id, DATOS_CIERRE)
    assert entity.estado == EstadoFabricacion.CERRADA
    assert entity.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    inventario.ingresar.assert_not_awaited()
    inventario.descontar.assert_not_awaited()


@pytest.mark.anyio
async def test_sincronizacion_legacy_requiere_conciliacion(make_service):
    entity = make_fabricacion(
        estado=EstadoFabricacion.CERRADA, sincronizacion=EstadoSincronizacion.NO_SINCRONIZADO
    )
    service, repository, _, inventario = make_service(entity)
    with pytest.raises(DomainError) as error:
        await service.sincronizar(entity.id)
    assert error.value.status_code == 503
    assert "conciliación" in error.value.extra["motivo"]
    repository.save_cierre.assert_not_called()
    inventario.ingresar.assert_not_awaited()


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


@pytest.mark.anyio
async def test_listar_calcula_offset_de_pagina_y_devuelve_resultados(make_service):
    service, repository, _, inventario = make_service()
    repository.listar_resumen.return_value = ([], 21)
    pagina, filtros = ConsultaFabricaciones(pagina=3, estado="Validada").validar_filtros(-5)

    result = await service.listar(pagina, filtros)

    assert result.model_dump() == {"items": [], "pagina": 3, "tamano": 20, "total": 21}
    repository.listar_resumen.assert_called_once_with(filtros, 40, 20, None)
    inventario.consultar_disponibilidad.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "captura",
    [
        None,
        {"version": "1", "items": FORMULA["items"]},
        {**FORMULA, "formulaId": "form-otra"},
        {**FORMULA, "items": [{**FORMULA["items"][0], "cantidad": 90}]},
        {**FORMULA, "items": [{**FORMULA["items"][0], "unidad": "kg"}]},
        {**FORMULA, "items": [{**FORMULA["items"][0], "codigo": "BRONCE"}]},
        {**FORMULA, "items": []},
    ],
)
async def test_iniciar_invalida_si_la_formula_no_coincide_con_la_validada(make_service, captura):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA, formula_snapshot=captura)
    service, repo, _, inventario = make_service(entity)
    with pytest.raises(DomainError, match="volver a validar") as error:
        await service.iniciar(entity.id, {"role": "GERENTE_FABRICACION"})
    assert error.value.status_code == 409
    assert entity.estado == EstadoFabricacion.REGISTRADA
    assert entity.formula_snapshot is None
    assert entity.started_at is None
    repo.save.assert_called_once_with(entity)
    inventario.consultar_disponibilidad.assert_not_awaited()

@pytest.mark.anyio
async def test_validacion_suma_materias_primas_y_usa_total_de_terceros(make_service, monkeypatch):
    monkeypatch.setattr(settings, "inventario_tercero_por_tipo", {
        "Motosierra": "AT-00001", "Kit complementario": "AT-00002",
    })
    entity = make_fabricacion(insumos_terceros=[
        {"tipo": "Motosierra", "cantidad": 1},
        {"tipo": "Motosierra", "cantidad": 2},
        {"tipo": "Kit complementario", "cantidad": 1},
    ])
    service, repo, materiales, inventario = make_service(entity)
    item = FORMULA["items"][0]
    materiales.obtener_formula.return_value = {
        **FORMULA, "items": [{**item, "cantidad": 0.25}, {**item, "cantidad": 0.75}],
    }
    inventario.consultar_disponibilidad.side_effect = [
        {"disponible": 2.5, "unidadMedida": "g"},
        {"disponible": 2},
        {"disponible": 1},
    ]
    resultado, faltantes = await service.validar(entity.id)
    assert resultado.estado == EstadoFabricacion.REGISTRADA
    assert [(x["codigoMaterial"], x["requerido"], x["faltante"]) for x in faltantes] == [
        ("ACERO", 3, 0.5), ("AT-00001", 3, 1),
    ]
    assert [x.args[0] for x in inventario.consultar_disponibilidad.await_args_list] == [
        "ACERO", "AT-00001", "AT-00002",
    ]
    repo.save.assert_not_called()
    inventario.ingresar.assert_not_awaited()
    inventario.descontar.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("items", [
    [FORMULA["items"][0], {**FORMULA["items"][0], "unidad": "kg"}],
    [{**FORMULA["items"][0], "unidad": "und", "cantidad": 0.5}],
])
async def test_validacion_rechaza_requerimientos_incompatibles_sin_consultar_stock(make_service, items):
    entity = make_fabricacion()
    service, repo, materiales, inventario = make_service(entity)
    materiales.obtener_formula.return_value = {**FORMULA, "items": items}

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)
    assert error.value.status_code == 409
    inventario.consultar_disponibilidad.assert_not_awaited()
    repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize(("ficha", "status", "mensaje"), [
    ({"disponible": "NaN"}, 503, "El módulo de Inventario no está disponible por el momento"),
    ({"disponible": True}, 503, "El módulo de Inventario no está disponible por el momento"),
    ({"disponible": -1}, 503, "El módulo de Inventario no está disponible por el momento"),
    ({"disponible": 500, "tipo": "PRODUCTO_TERMINADO", "unidadMedida": "g"}, 409,
     "El tipo del insumo MP-00001 no coincide con Inventario"),
    ({"disponible": 500, "tipo": "MATERIA_PRIMA", "unidadMedida": "kg"}, 409,
     "La unidad del insumo MP-00001 no coincide con Inventario"),
])
async def test_validacion_http_distingue_errores_de_stock_tipo_y_unidad(
    make_service, monkeypatch, ficha, status, mensaje,
):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_formula_por_referencia", {"MAT-1": "form-001"})
    entity = make_fabricacion()
    service, repo, materiales, inventario = make_service(entity)
    materiales.buscar_formulas.return_value = []
    materiales.obtener_formula.return_value = {
        "formulaId": "form-001", "version": 1, "estado": "APROBADA", "componentes": [
            {"sku": "MP-00001", "nombre": "Acero", "cantidad": 100, "unidadMedida": "g"},
        ],
    }
    inventario.consultar_disponibilidad.return_value = ficha

    with pytest.raises(DomainError) as error:
        await service.validar(entity.id)
    assert (error.value.status_code, error.value.message) == (status, mensaje)
    assert entity.estado == EstadoFabricacion.REGISTRADA
    repo.save.assert_not_called()
    inventario.ingresar.assert_not_awaited()
    inventario.descontar.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(("formula", "status", "mensaje"), [
    ({}, 404, "No existe una fórmula para esa referencia"),
    ({"version": 1}, 409, "La fórmula está incompleta"),
    ({"estado": "APROBADA", "version": 1, "items": []}, 409, "La fórmula está incompleta"),
])
async def test_iniciar_distingue_formula_ausente_e_incompleta(make_service, formula, status, mensaje):
    entity = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    service, repo, materiales, _ = make_service(entity)
    materiales.obtener_formula.return_value = formula
    with pytest.raises(DomainError) as error:
        await service.iniciar(entity.id, {"role": "GERENTE_FABRICACION"})
    assert (error.value.status_code, error.value.message) == (status, mensaje)
    assert entity.estado == EstadoFabricacion.VALIDADA
    repo.save.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("anterior", ["mock", None])
async def test_inicio_http_invalida_validacion_sin_evidencia_http(make_service, monkeypatch, anterior):
    monkeypatch.setattr(settings, "external_mode", "http")
    orden = make_fabricacion(estado=EstadoFabricacion.VALIDADA, formula_snapshot=FORMULA)
    orden.modo_produccion = anterior
    service, repo, _, _ = make_service(orden)
    monkeypatch.setattr(service, "_consultar_formula", AsyncMock(return_value=FORMULA))
    with pytest.raises(DomainError, match="requiere volver a validar") as fallo:
        await service.iniciar(orden.id, {"role": "GERENTE_FABRICACION"})
    assert fallo.value.status_code == 409
    assert orden.estado == EstadoFabricacion.REGISTRADA
    assert orden.modo_produccion is None
    repo.save.assert_called_once_with(orden)


@pytest.mark.anyio
@pytest.mark.parametrize("modo", ["mock", "http"])
async def test_validar_e_iniciar_registran_modo_verificado(make_service, monkeypatch, modo):
    monkeypatch.setattr(settings, "external_mode", modo)
    orden = make_fabricacion()
    service, _, _, inventario = make_service(orden)
    monkeypatch.setattr(service, "_consultar_formula", AsyncMock(return_value=FORMULA))
    inventario.consultar_disponibilidad.return_value = {
        "disponible": 1000, "tipo": "MATERIA_PRIMA", "unidadMedida": "g",
    }
    validada, faltantes = await service.validar(orden.id)
    assert not faltantes
    assert validada.modo_produccion == modo
    iniciada = await service.iniciar(orden.id, {"role": "GERENTE_FABRICACION"})
    assert iniciada.modo_produccion == modo
    assert iniciada.estado == EstadoFabricacion.EN_PROCESO


@pytest.mark.anyio
@pytest.mark.parametrize(("unidad", "version", "estado_http"), [
    *((unidad, 0, 200) for unidad in ("und", "g", "kg", "mL", "L", "m")),
    ("m3", 1, 409), ("ml", 1, 409), ("g", "1", 409), ("g", True, 409), ("g", 1.5, 409),
])
async def test_formula_http_usa_unidades_exactas_y_version_entera(
    make_service, monkeypatch, unidad, version, estado_http,
):
    monkeypatch.setattr(settings, "external_mode", "http")
    orden = make_fabricacion(estado=EstadoFabricacion.VALIDADA)
    orden.referencia_material = "CAD-001"
    orden.modo_produccion = "http"
    monkeypatch.setattr(settings, "materiales_formula_por_referencia", {"CAD-001": "form-001"})
    service, repo, materiales, _ = make_service(orden)
    materiales.buscar_formulas.return_value = []
    materiales.obtener_formula.return_value = {
        "formulaId": "form-001", "nombre": "Fórmula", "version": version,
        "estado": "APROBADA",
        "componentes": [{"sku": "MP-00001", "nombre": "Acero", "cantidad": 1, "unidadMedida": unidad}],
    }
    if estado_http == 409:
        with pytest.raises(DomainError) as error:
            await service.formula(orden.id)
        assert error.value.status_code == 409
        repo.save.assert_not_called()
    else:
        orden.formula_snapshot = {
            "formulaId": "form-001", "version": version,
            "items": [{"codigo": "MP-00001", "descripcion": "Acero", "cantidad": 1, "unidad": unidad}],
        }
        assert (await service.formula(orden.id))["insumos"][0]["unidadMedida"] == unidad
        iniciada = await service.iniciar(orden.id, {"role": "GERENTE_FABRICACION"})
        assert iniciada.formula_version == str(version)
        assert iniciada.estado == EstadoFabricacion.EN_PROCESO

@pytest.mark.anyio
@pytest.mark.parametrize("nueva", [True, False])
@pytest.mark.parametrize(("estado", "operacion"), [
    (EstadoFabricacion.REGISTRADA, "validar"),
    (EstadoFabricacion.VALIDADA, "iniciar"),
    (EstadoFabricacion.EN_PROCESO, "cerrar"),
    (EstadoFabricacion.CERRADA, "sincronizar"),
])
async def test_cadena_http_no_avanza_ni_envia_movimientos(make_service, monkeypatch, nueva, estado, operacion):
    monkeypatch.setattr(settings, "external_mode", "http")
    orden = make_fabricacion(
        estado=estado, sincronizacion=EstadoSincronizacion.NO_SINCRONIZADO,
        formula_snapshot=None if nueva else FORMULA,
    )
    orden.tipo_producto = TipoProducto.CADENA
    orden.ensamblaje_cadena = nueva
    orden.modo_produccion = "http"
    servicio, repo, materiales, inventario = make_service(orden)
    args = {
        "validar": (), "iniciar": ({"role": "GERENTE_FABRICACION"},),
        "cerrar": (DATOS_CIERRE,), "sincronizar": (),
    }
    with pytest.raises(DomainError, match="componentes y descuentos verificados") as error:
        await getattr(servicio, operacion)(orden.id, *args[operacion])
    assert error.value.status_code == 409
    assert orden.estado == estado
    repo.save.assert_not_called()
    repo.save_cierre.assert_not_called()
    materiales.obtener_formula.assert_not_awaited()
    inventario.consultar_disponibilidad.assert_not_awaited()
    inventario.ingresar.assert_not_awaited()
    inventario.descontar.assert_not_awaited()

@pytest.mark.anyio
@pytest.mark.parametrize(("por_unidad", "esperada"), [("0.335", "1.01"), ("0.25", "0.75")])
async def test_plan_normalizado_se_usa_en_validacion_detalle_inicio_y_cierre(
    make_service, por_unidad, esperada,
):
    orden = make_fabricacion(insumos_terceros=[])
    servicio, _, materiales, inventario = make_service(orden)
    materiales.obtener_formula.return_value = {
        **FORMULA, "items": [{**FORMULA["items"][0], "cantidad": por_unidad}],
    }
    inventario.consultar_disponibilidad.return_value = {"disponible": esperada, "unidadMedida": "g"}
    _, faltantes = await servicio.validar(orden.id)
    assert not faltantes
    assert orden.formula_snapshot["planConsumo"][0]["cantidad"] == esperada
    assert str(servicio.detalle(orden.id).materialesPrevistos[0].cantidad) == esperada
    await servicio.iniciar(orden.id, {"role": "GERENTE_FABRICACION"})
    await servicio.cerrar(orden.id, DATOS_CIERRE)
    assert inventario.descontar.await_args.args[2] == [{"codigo": "ACERO", "cantidad": esperada}]
    assert str(servicio.detalle(orden.id).materialesConsumidos[0].cantidad) == esperada


@pytest.mark.parametrize(("valores", "unidad", "esperada"), [
    (["0.004", "0.004"], "g", "0.02"),
    (["0.003"], "g", None),
    (["0.5"], "und", None),
    (["NaN"], "kg", None),
    (["Infinity"], "kg", None),
    (["1", "1"], "und", "6"),
])
def test_plan_consolida_antes_de_normalizar_y_rechaza_cantidades_invalidas(
    make_service, valores, unidad, esperada,
):
    servicio, _, _, _ = make_service()
    formula = {"items": [
        {**FORMULA["items"][0], "cantidad": valor, "unidad": unidad} for valor in valores
    ]}
    if esperada is None:
        with pytest.raises(DomainError) as error:
            servicio._plan_consumo(formula, 3, [])
        assert error.value.status_code == 409
    else:
        assert servicio._plan_consumo(formula, 3, [])[0]["cantidad"] == esperada


@pytest.mark.anyio
async def test_cierre_historico_no_redondea_una_captura_ya_iniciada(make_service):
    captura = {**FORMULA, "items": [{**FORMULA["items"][0], "cantidad": 0.335}]}
    orden = make_fabricacion(estado=EstadoFabricacion.EN_PROCESO, formula_snapshot=captura)
    servicio, _, _, inventario = make_service(orden)
    await servicio.cerrar(orden.id, DATOS_CIERRE)
    assert orden.formula_snapshot == captura
    assert orden.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    inventario.ingresar.assert_not_awaited()
    inventario.descontar.assert_not_awaited()


@pytest.mark.anyio
async def test_inicio_historico_incompatible_preserva_captura(make_service):
    captura = {**FORMULA, "items": [{**FORMULA["items"][0], "cantidad": 0.335}]}
    orden = make_fabricacion(estado=EstadoFabricacion.VALIDADA, formula_snapshot=captura)
    servicio, repo, materiales, _ = make_service(orden)
    materiales.obtener_formula.return_value = captura
    with pytest.raises(DomainError, match="conciliaci") as error:
        await servicio.iniciar(orden.id, {"role": "GERENTE_FABRICACION"})
    assert error.value.status_code == 409
    assert orden.estado == EstadoFabricacion.VALIDADA
    assert orden.formula_snapshot == captura
    repo.save.assert_not_called()
