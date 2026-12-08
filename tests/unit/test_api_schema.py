import pytest

from app.application.schemas.fabricacion_schema import (
    CierreResult,
    FabricacionCierre,
    FabricacionCreate,
    FabricacionDetalle,
    FabricacionesListado,
    FabricacionRegistrada,
    FabricacionUpdate,
    FormulaRead,
    InicioResult,
    ModificacionResult,
    NotificacionFabricacionRequest,
    ValidacionResult,
)
from app.application.schemas.notificacion_schema import (
    NotificacionCallback,
    NotificacionesStockListado,
)
from app.main import app


def test_acepta_los_nombres_del_contrato_json():
    payload = FabricacionCreate.model_validate(
        {
            "tipoProducto": "Cadena",
            "referenciaProducto": "CAD-3/8-050",
            "cantidad": 20,
            "especificaciones": {"paso": "3/8"},
            "insumosTerceros": [{"tipo": "Motosierra", "cantidad": 20}],
            "observaciones": "texto",
        }
    )
    assert payload.tipo_producto == "Cadena"
    assert payload.referencia_material == "CAD-3/8-050"
    assert payload.insumos_terceros == [{"tipo": "Motosierra", "cantidad": 20}]


def test_acepta_los_nombres_internos_y_campos_opcionales_vacios():
    payload = FabricacionCreate(referencia_material="MAT-1", tipo_producto="Cadena", cantidad=1)
    assert payload.referencia_material == "MAT-1"
    assert payload.especificaciones is None
    assert payload.insumos_terceros is None
    assert payload.observaciones is None

def test_openapi_publica_obligatorios_ejemplos_y_respuestas_por_proceso():
    api = app.openapi()
    registro = api["components"]["schemas"]["FabricacionCreate"]
    assert set(registro["required"]) == {"tipoProducto", "referenciaProducto", "cantidad", "especificaciones"}
    regla = registro["allOf"][0]
    assert regla["if"]["properties"]["tipoProducto"]["const"] == "Cuchilla"
    assert regla["then"]["required"] == ["formulaId"]
    cadena, cuchilla = registro["examples"]
    assert cadena["tipoProducto"] == "Cadena" and "formulaId" not in cadena
    assert cuchilla["tipoProducto"] == "Cuchilla" and cuchilla["formulaId"]
    rutas = api["paths"]
    assert rutas["/fabricaciones"]["post"]["requestBody"]["required"] is True
    assert {"404", "409", "503"} <= rutas["/fabricaciones"]["post"]["responses"].keys()
    assert "409" in rutas["/fabricaciones/{fabricacion_id}/cierre"]["post"]["responses"]
    assert "503" in rutas["/fabricaciones/{fabricacion_id}/sincronizacion"]["post"]["responses"]

def test_swagger_registro_muestra_ejemplos_seleccionables_y_orden_de_campos():
    api = app.openapi()
    schema = api["components"]["schemas"]["FabricacionCreate"]
    assert list(schema["properties"]) == [
        "tipoProducto", "referenciaProducto", "cantidad", "especificaciones",
        "formulaId", "insumosTerceros", "observaciones",
    ]
    body = api["paths"]["/fabricaciones"]["post"]["requestBody"]["content"]["application/json"]
    assert set(body["examples"]) == {"cadena", "cuchilla"}
    for nombre, ejemplo in body["examples"].items():
        orden = FabricacionCreate.model_validate(ejemplo["value"])
        assert orden.tipo_producto.lower() == nombre
        assert bool(orden.formula_id) == (nombre == "cuchilla")


@pytest.mark.parametrize(("ruta", "metodo", "codigo", "modelo"), [
    ("/fabricaciones", "post", "201", FabricacionRegistrada),
    ("/fabricaciones", "get", "200", FabricacionesListado),
    ("/fabricaciones/{fabricacion_id}", "patch", "200", ModificacionResult),
    ("/fabricaciones/{fabricacion_id}", "get", "200", FabricacionDetalle),
    ("/fabricaciones/{fabricacion_id}/formula", "get", "200", FormulaRead),
    ("/fabricaciones/{fabricacion_id}/validacion", "post", "200", ValidacionResult),
    ("/fabricaciones/{fabricacion_id}/inicio", "patch", "200", InicioResult),
    ("/fabricaciones/{fabricacion_id}/cierre", "post", "200", CierreResult),
    ("/fabricaciones/{fabricacion_id}/sincronizacion", "post", "200", CierreResult),
    ("/fabricaciones/notificaciones/stock-bajo", "get", "200", NotificacionesStockListado),
    ("/fabricaciones/desde-notificacion", "post", "201", FabricacionRegistrada),
])
def test_ejemplos_de_respuesta_cumplen_sus_esquemas(ruta, metodo, codigo, modelo):
    operacion = app.openapi()["paths"][ruta][metodo]
    ejemplo = dict(operacion["responses"][codigo]["content"]["application/json"]["example"])
    # FastAPI omite los valores nulos al serializar el documento OpenAPI.
    if modelo in (FabricacionDetalle, InicioResult, CierreResult):
        ejemplo.setdefault("observaciones", None)
    if modelo in (FabricacionDetalle, InicioResult):
        ejemplo.setdefault("closed_at", None)
    if modelo is FabricacionDetalle:
        movimientos = dict(ejemplo["movimientosInventario"])
        for campo in ("modo", "estadoIngreso", "estadoSalida"):
            movimientos.setdefault(campo, None)
        ejemplo["movimientosInventario"] = movimientos
    modelo.model_validate(ejemplo)
    assert operacion["security"]
    assert {"401", "403"} <= operacion["responses"].keys()


@pytest.mark.parametrize(("ruta", "metodo", "modelo"), [
    ("/fabricaciones/{fabricacion_id}", "patch", FabricacionUpdate),
    ("/fabricaciones/{fabricacion_id}/cierre", "post", FabricacionCierre),
    ("/fabricaciones/desde-notificacion", "post", NotificacionFabricacionRequest),
    ("/notificaciones/callbacks", "post", NotificacionCallback),
])
def test_ejemplos_de_solicitud_cumplen_sus_esquemas(ruta, metodo, modelo):
    body = app.openapi()["paths"][ruta][metodo]["requestBody"]
    assert body["required"]
    for ejemplo in body["content"]["application/json"]["examples"].values():
        modelo.model_validate(ejemplo["value"])


def test_documenta_404_de_hu09_y_formas_de_error_422():
    operacion = app.openapi()["paths"]["/fabricaciones/desde-notificacion"]["post"]
    respuestas = operacion["responses"]
    assert {"201", "401", "403", "404", "409", "422", "500", "503"} == respuestas.keys()
    assert respuestas["404"]["content"]["application/json"]["example"] == {
        "detail": "Notificación no encontrada",
    }
    contenido = respuestas["422"]["content"]["application/json"]
    tipos = [x["properties"]["detail"]["type"] for x in contenido["schema"]["oneOf"]]
    assert tipos == ["string", "array"]
    assert "datosRequeridos" in contenido["example"]


def test_callback_sin_cuerpo_de_respuesta_y_salud_publica():
    rutas = app.openapi()["paths"]
    callback = rutas["/notificaciones/callbacks"]["post"]
    assert "content" not in callback["responses"]["204"]
    assert {p["name"].lower() for p in callback["parameters"] if p["required"]} == {
        "x-notification-id", "x-timestamp", "x-signature",
    }
    assert "security" not in callback
    salud = rutas["/health"]["get"]
    assert "security" not in salud
    respuestas = salud["responses"]
    assert respuestas["200"]["content"]["application/json"]["example"] == {"status": "ok"}
    assert "503" in respuestas


def test_detalle_documenta_los_dos_nombres_sin_quitar_compatibilidad():
    campos = app.openapi()["components"]["schemas"]["FabricacionDetalle"]["properties"]
    for interno, publico in (
        ("referencia_material", "referenciaProducto"),
        ("tipo_producto", "tipoProducto"),
        ("insumos_terceros", "insumosTerceros"),
        ("sincronizacion", "sincronizacionInventario"),
    ):
        assert publico in campos
        assert publico in campos[interno]["description"]
