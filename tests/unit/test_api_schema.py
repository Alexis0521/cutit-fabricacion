from app.application.schemas.fabricacion_schema import FabricacionCreate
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
