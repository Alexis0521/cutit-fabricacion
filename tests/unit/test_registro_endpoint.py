"""POST /fabricaciones de punta a punta: ruta + servicio + repositorio (SQLite), Materiales simulado."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.application.services import fabricacion_service as service_module
from app.core.config import settings
from app.core.security import current_user
from app.domain.enums.estados import EstadoFabricacion
from app.infrastructure.database.connection import Base, get_db
from app.infrastructure.database.models import FabricacionModel
from app.infrastructure.external.materiales_client import MaterialesClient
from app.main import app

PAYLOAD = {
    "tipoProducto": "Cadena",
    "referenciaProducto": "CAD-3/8-050",
    "cantidad": 20,
    "especificaciones": {"paso": "3/8", "calibre": "0.050"},
    "insumosTerceros": [{"tipo": "Motosierra", "cantidad": 20}],
    "observaciones": "texto",
}


class MaterialesSimulado:
    resultado: object = {"id": "CAD-3/8-050"}
    estado_formula = "APROBADA"

    async def obtener_material(self, referencia: str):
        if isinstance(self.resultado, Exception):
            raise self.resultado
        return self.resultado

    async def obtener_formula(self, formula_id: str):
        return {
            "formulaId": formula_id,
            "nombre": "CAD-3/8-050",
            "estado": self.estado_formula,
            "version": 1,
            "componentes": [],
        }


def http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "http://materials/materiales/X")
    return httpx.HTTPStatusError(
        "error", request=request, response=httpx.Response(status, request=request)
    )


@pytest.fixture
def entorno(monkeypatch: pytest.MonkeyPatch):
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    materiales = MaterialesSimulado()
    monkeypatch.setattr(settings, "external_mode", "mock")

    def get_db_test():
        with session_factory() as db:
            yield db

    monkeypatch.setattr(service_module, "MaterialesClient", lambda: materiales)
    anterior = app.dependency_overrides.copy()
    app.dependency_overrides[get_db] = get_db_test
    app.dependency_overrides[current_user] = lambda: {
        "role": "FABRICANTE",
        "sub": "fab-1",
    }

    yield TestClient(app), materiales, session_factory

    app.dependency_overrides.clear()
    app.dependency_overrides.update(anterior)
    engine.dispose()


def test_registro_exitoso_devuelve_201_y_persiste_la_orden(entorno):
    client, _, session_factory = entorno

    response = client.post("/fabricaciones", json=PAYLOAD)

    assert response.status_code == 201
    assert response.json() == {
        "mensaje": "Orden de fabricación registrada correctamente",
        "id": "ORD-000001",
        "estado": "Registrada",
    }
    with session_factory() as db:
        orden = db.get(FabricacionModel, "ORD-000001")
        assert orden is not None
        assert orden.especificaciones == PAYLOAD["especificaciones"]
        assert orden.insumos_terceros == PAYLOAD["insumosTerceros"]
        assert orden.observaciones == "texto"
        assert orden.created_at is not None


def test_los_identificadores_son_consecutivos_y_no_cambian(entorno):
    client, _, _ = entorno

    ids = [client.post("/fabricaciones", json=PAYLOAD).json()["id"] for _ in range(3)]
    assert ids == ["ORD-000001", "ORD-000002", "ORD-000003"]

    detalle = client.get("/fabricaciones/ORD-000002", headers={})
    assert detalle.status_code == 200
    assert detalle.json()["id"] == "ORD-000002"
    assert detalle.json()["estado"] == "Registrada"


def test_una_orden_rechazada_no_consume_identificador(entorno):
    client, _, _ = entorno

    assert client.post("/fabricaciones", json={**PAYLOAD, "cantidad": 0}).status_code == 422
    assert client.post("/fabricaciones", json=PAYLOAD).json()["id"] == "ORD-000001"


@pytest.mark.parametrize(
    ("cambios", "mensaje"),
    [
        ({"tipoProducto": "Motosierra"}, "El tipo de producto no es válido"),
        ({"insumosTerceros": [{"tipo": "Tornillo", "cantidad": 2}]}, "Los insumos de terceros no son válidos"),
        ({"insumosTerceros": [{"tipo": "Motosierra", "cantidad": -5}]}, "Los insumos de terceros no son válidos"),
        ({"insumosTerceros": [{"tipo": "Kit complementario"}]}, "Los insumos de terceros no son válidos"),
        ({"insumosTerceros": [{"cantidad": 2}]}, "Los insumos de terceros no son válidos"),
        ({"especificaciones": {"paso": []}}, "Faltan las especificaciones técnicas"),
        ({"cantidad": 0}, "La cantidad debe ser un número entero mayor que cero"),
        ({"cantidad": 2.5}, "La cantidad debe ser un número entero mayor que cero"),
        ({"especificaciones": {}}, "Faltan las especificaciones técnicas"),
        ({"observaciones": "x" * 251}, "Las observaciones no pueden superar 250 caracteres"),
    ],
)
def test_datos_invalidos_devuelven_422_y_no_crean_orden(entorno, cambios, mensaje):
    client, _, session_factory = entorno

    response = client.post("/fabricaciones", json={**PAYLOAD, **cambios})

    assert response.status_code == 422
    assert response.json() == {"detail": mensaje}
    with session_factory() as db:
        assert db.query(FabricacionModel).count() == 0


def test_datos_faltantes_indican_cual_falta(entorno):
    client, _, _ = entorno

    response = client.post("/fabricaciones", json={"tipoProducto": "Cadena"})

    assert response.status_code == 422
    cuerpo = response.json()
    assert cuerpo["detail"] == "Faltan datos obligatorios"
    assert [f["campo"] for f in cuerpo["faltantes"]] == [
        "referenciaProducto",
        "cantidad",
        "especificaciones",
    ]


@pytest.mark.parametrize("cuerpo", [None, {}])
def test_cuerpo_vacio_devuelve_422_con_todos_los_faltantes(entorno, cuerpo):
    client, _, _ = entorno

    response = client.post("/fabricaciones", json=cuerpo)

    assert response.status_code == 422
    assert response.json()["detail"] == "Faltan datos obligatorios"
    assert len(response.json()["faltantes"]) == 4


def test_referencia_inexistente_devuelve_422(entorno, monkeypatch):
    client, _, _ = entorno

    async def falla(*_):
        raise http_error(404)

    monkeypatch.setattr(service_module.InventarioClient, "consultar_disponibilidad", falla)

    response = client.post("/fabricaciones", json=PAYLOAD)

    assert response.status_code == 422
    assert response.json() == {"detail": "La referencia de producto no es válida"}


@pytest.mark.parametrize("modo", ["mock", "http"])
@pytest.mark.parametrize(
    ("estado", "mensaje"),
    [
        ("BORRADOR", "La fórmula de la referencia aún no está aprobada"),
        ("EVALUANDO_PATENTE", "La fórmula de la referencia aún no está aprobada"),
        (
            "RECHAZADA_POR_INFRACCION",
            "La fórmula de la referencia fue rechazada por infracción de patente y no puede fabricarse",
        ),
        ("DESCONTINUADA", "La fórmula de la referencia aún no está aprobada"),
    ],
)
def test_registro_exige_formula_aprobada_antes_de_persistir(
    entorno, monkeypatch, modo, estado, mensaje
):
    client, materiales, session_factory = entorno
    monkeypatch.setattr(settings, "external_mode", modo)
    async def consultar(*_):
        return {"tipo": "PRODUCTO_TERMINADO"}

    monkeypatch.setattr(service_module.InventarioClient, "consultar_disponibilidad", consultar)
    payload = {**PAYLOAD, "tipoProducto": "Cuchilla", "formulaId": "form-001"}

    materiales.estado_formula = estado

    response = client.post("/fabricaciones", json=payload)

    assert response.status_code == 409
    assert response.json() == {"detail": mensaje}
    with session_factory() as db:
        assert db.query(FabricacionModel).count() == 0

    materiales.estado_formula = "APROBADA"
    aprobada = client.post("/fabricaciones", json=payload)
    assert aprobada.status_code == 201
    assert aprobada.json()["id"] == "ORD-000001"


@pytest.mark.parametrize(
    "falla", [httpx.ConnectError("caído"), httpx.ReadTimeout("lento"), http_error(502)]
)
def test_materiales_no_disponible_devuelve_503(entorno, falla, monkeypatch):
    client, materiales, _ = entorno

    async def fallar(*_):
        raise falla

    monkeypatch.setattr(materiales, "obtener_formula", fallar)

    response = client.post("/fabricaciones", json=CUCHILLA)

    assert response.status_code == 503
    assert response.json() == {"detail": "El módulo de Materiales no está disponible por el momento"}


def test_error_inesperado_devuelve_500(entorno, monkeypatch):
    client, _, _ = entorno

    async def fallar(*_):
        raise RuntimeError("fallo inesperado")

    monkeypatch.setattr(service_module.InventarioClient, "consultar_disponibilidad", fallar)

    response = client.post("/fabricaciones", json=PAYLOAD)

    assert response.status_code == 500
    assert response.json() == {
        "detail": "La operación no pudo completarse, intente nuevamente más tarde"
    }


def test_rol_sin_permiso_devuelve_403(entorno):
    client, _, _ = entorno
    app.dependency_overrides[current_user] = lambda: {
        "role": "ENCARGADO_ENSAMBLAJE"
    }

    response = client.post("/fabricaciones", json=PAYLOAD)

    assert response.status_code == 403
    assert response.json() == {"detail": "No tiene autorización para realizar esta operación"}


def test_sin_credenciales_devuelve_401(entorno):
    client, _, _ = entorno
    del app.dependency_overrides[current_user]

    response = client.post("/fabricaciones", json=PAYLOAD)

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}

@pytest.mark.parametrize("campo", ["insumosTerceros", "insumos_terceros"])
def test_modificacion_persiste_insumos_normalizados_e_invalida_orden(entorno, campo):
    client, _, session_factory = entorno
    creada = client.post("/fabricaciones", json=PAYLOAD)
    assert creada.status_code == 201
    orden_id = creada.json()["id"]
    with session_factory() as db:
        orden = db.get(FabricacionModel, orden_id)
        assert orden is not None
        orden.estado = EstadoFabricacion.VALIDADA
        db.commit()

    rechazada = client.patch(
        f"/fabricaciones/{orden_id}",
        json={campo: [{"tipo": "Kit complementario", "cantidad": -1}]},
    )
    assert rechazada.status_code == 422
    with session_factory() as db:
        orden = db.get(FabricacionModel, orden_id)
        assert orden is not None
        assert orden.estado == EstadoFabricacion.VALIDADA
        assert orden.insumos_terceros == PAYLOAD["insumosTerceros"]

    respuesta = client.patch(f"/fabricaciones/{orden_id}", json={
        campo: [{"tipo": " Kit complementario ", "cantidad": 3}],
        "especificaciones": {"atributo_tecnico": 0, "vacio": ""},
    })

    assert respuesta.status_code == 200
    assert respuesta.json() == {
        "mensaje": "Orden de fabricación modificada correctamente",
        "id": orden_id,
        "estado": "Registrada",
    }
    with session_factory() as db:
        orden = db.get(FabricacionModel, orden_id)
        assert orden is not None
        assert orden.especificaciones == {"atributo_tecnico": 0}
        assert orden.insumos_terceros == [{"tipo": "Kit complementario", "cantidad": 3}]


@pytest.mark.parametrize("modificar", [False, True])
def test_limite_de_cantidad_del_integer_postgresql(entorno, modificar):
    cliente, _, sesiones = entorno
    if modificar:
        orden_id = cliente.post("/fabricaciones", json=PAYLOAD).json()["id"]

        def enviar(cantidad):
            return cliente.patch(f"/fabricaciones/{orden_id}", json={"cantidad": cantidad})
    else:
        def enviar(cantidad):
            return cliente.post("/fabricaciones", json={**PAYLOAD, "cantidad": cantidad})

    limite = 2**31 - 1
    aceptada = enviar(limite)
    assert aceptada.status_code == (200 if modificar else 201)
    orden_id = aceptada.json()["id"]
    rechazada = enviar(limite + 1)
    assert rechazada.status_code == 422
    assert rechazada.json()["detail"] == "La cantidad debe ser un número entero mayor que cero"
    with sesiones() as db:
        assert db.get(FabricacionModel, orden_id).cantidad == limite

CUCHILLA = {
    "tipoProducto": "Cuchilla", "referenciaProducto": "PT-00002",
    "formulaId": "form-042", "cantidad": 2, "especificaciones": {"espesor": "2 mm"},
}


@pytest.fixture
def externos_cuchilla(entorno, monkeypatch):
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "materiales_base_url", "https://materiales.example")
    monkeypatch.setattr(settings, "inventario_base_url", "https://inventario.example")
    monkeypatch.setattr(settings, "materiales_api_key", SecretStr("materiales-test"))
    monkeypatch.setattr(settings, "inventario_api_key", SecretStr("inventario-test"))
    monkeypatch.setattr(settings, "materiales_formula_por_referencia", {"PT-00002": "form-999"})
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", {"PT-00002": "PT-99999"})
    monkeypatch.setattr(service_module, "MaterialesClient", MaterialesClient)
    original = httpx.AsyncClient

    def instalar(handler):
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: original(
            transport=httpx.MockTransport(handler), **kw,
        ))

    return instalar


def ficha_formula(**cambios):
    return {
        "formulaId": "form-042", "nombre": "Mezcla sin referencia comercial",
        "estado": "APROBADA", "version": 2,
        "componentes": [{"sku": "MP-00001", "nombre": "Acero", "cantidad": 3, "unidadMedida": "g"}],
        **cambios,
    }


@pytest.mark.parametrize(("cantidad", "esperada"), [
    ("3", "6"), ("0.5024999999999999999999999", "1"),
])
def test_cuchilla_http_conserva_asociacion_en_todo_el_flujo(entorno, externos_cuchilla, cantidad, esperada):
    cliente, _, sesiones = entorno
    movimientos = []

    def responder(request):
        ruta = request.url.path
        if request.url.host == "materiales.example":
            assert ruta == "/formulas/form-042"
            assert request.method == "GET"
            cuerpo = json.dumps(ficha_formula()).replace('"cantidad": 3', '"cantidad": ' + cantidad)
            return httpx.Response(200, content=cuerpo)
        if request.method == "GET":
            assert ruta in ("/inventario/articulos/PT-00002", "/inventario/articulos/MP-00001")
            producto = ruta.endswith("PT-00002")
            return httpx.Response(200, json={
                "codigo": ruta.rsplit("/", 1)[-1], "existencias": 50,
                "tipo": "PRODUCTO_TERMINADO" if producto else "MATERIA_PRIMA",
                "unidadMedida": None if producto else "g",
            })
        movimientos.append((ruta, json.loads(request.content)))
        return httpx.Response(201, json={"mensaje": "ok", "lineasRechazadas": []})

    externos_cuchilla(responder)
    respuesta = cliente.post("/fabricaciones", json=CUCHILLA)
    assert respuesta.status_code == 201
    orden = respuesta.json()["id"]
    ruta = f"/fabricaciones/{orden}"
    assert cliente.get(ruta + "/formula").json()["insumos"][0]["codigoMaterial"] == "MP-00001"
    assert cliente.patch(ruta, json={"formulaId": "form-999"}).status_code == 422
    assert cliente.post(ruta + "/validacion").status_code == 200
    assert cliente.patch(ruta + "/inicio").status_code == 200
    cierre = cliente.post(ruta + "/cierre", json={
        "cantidadProducida": 2, "fechaCierre": service_module._hoy_inventario().isoformat(),
    })
    assert cierre.json()["sincronizacion"] == "Sincronizado"
    assert movimientos[0][1]["codigo"] == "PT-00002"
    assert movimientos[1][1]["lineas"] == [{"codigo": "MP-00001", "cantidad": esperada}]
    assert cliente.get(ruta).json()["formulaId"] == "form-042"
    with sesiones() as db:
        guardada = db.get(FabricacionModel, orden)
        assert guardada.formula_id == "form-042"
        assert guardada.formula_version == "2"
        assert guardada.formula_snapshot["formulaId"] == "form-042"


@pytest.mark.parametrize(("externo", "codigo", "respuesta"), [
    ("materiales", 404, 404), ("materiales", 500, 503), ("formula_estado", 200, 409),
    ("formula_id", 200, 409), ("inventario", 404, 422), ("inventario", 503, 503),
    ("tipo", 200, 422),
])
def test_cuchilla_http_rechaza_dependencias_invalidas(
    entorno, externos_cuchilla, externo, codigo, respuesta,
):
    cliente, _, sesiones = entorno

    def responder(request):
        if request.url.host == "inventario.example":
            assert request.url.path == "/inventario/articulos/PT-00002"
            if externo == "inventario":
                return httpx.Response(codigo)
            return httpx.Response(200, json={
                "codigo": "PT-00002", "existencias": 4, "unidadMedida": None,
                "tipo": "ARTICULO_TERCEROS" if externo == "tipo" else "PRODUCTO_TERMINADO",
            })
        assert request.url.path == "/formulas/form-042"
        if externo == "materiales":
            return httpx.Response(codigo)
        return httpx.Response(200, json=ficha_formula(
            estado="BORRADOR" if externo == "formula_estado" else "APROBADA",
            formulaId="form-999" if externo == "formula_id" else "form-042",
        ))

    externos_cuchilla(responder)
    assert cliente.post("/fabricaciones", json=CUCHILLA).status_code == respuesta
    with sesiones() as db:
        assert db.get(FabricacionModel, "ORD-000001") is None


def test_cuchilla_mock_exige_id_y_lo_persiste(entorno):
    cliente, _, _ = entorno
    respuesta = cliente.post("/fabricaciones", json={**CUCHILLA, "formulaId": None})
    assert respuesta.status_code == 422
    assert respuesta.json()["faltantes"][0]["campo"] == "formulaId"
    creada = cliente.post("/fabricaciones", json=CUCHILLA)
    assert creada.status_code == 201
    assert cliente.get(f"/fabricaciones/{creada.json()['id']}").json()["formulaId"] == "form-042"

@pytest.mark.parametrize(("codigo", "tipo", "esperado"), [
    (200, "PRODUCTO_TERMINADO", 201), (200, "ARTICULO_TERCEROS", 422),
    (404, "PRODUCTO_TERMINADO", 422), (503, "PRODUCTO_TERMINADO", 503),
])
def test_cadena_http_valida_producto_y_nunca_consulta_materiales(
    entorno, externos_cuchilla, codigo, tipo, esperado,
):
    cliente, _, sesiones = entorno

    def responder(request):
        assert request.url.host == "inventario.example"
        assert request.url.path == "/inventario/articulos/PT-00002"
        assert request.method == "GET"
        return httpx.Response(codigo, json={
            "codigo": "PT-00002", "tipo": tipo,
            "existencias": 1, "unidadMedida": None, "nombre": "Nombre sin informacion de tipo",
        })

    externos_cuchilla(responder)
    cadena = {**CUCHILLA, "tipoProducto": "Cadena"}
    del cadena["formulaId"]
    resultado = cliente.post("/fabricaciones", json=cadena)
    assert resultado.status_code == esperado
    if esperado == 201:
        orden_id = resultado.json()["id"]
        ruta = f"/fabricaciones/{orden_id}"
        assert cliente.get(ruta + "/formula").status_code == 404
        assert cliente.post(ruta + "/validacion").status_code == 409
        assert cliente.patch(ruta, json={"cantidad": 3}).status_code == 200
        detalle = cliente.get(ruta).json()
        assert detalle["formulaId"] is None
        assert detalle["cantidad"] == 3
        assert detalle["materialesPrevistos"] == detalle["materialesConsumidos"] == []
        with sesiones() as db:
            assert db.get(FabricacionModel, orden_id).ensamblaje_cadena


def test_cadena_mock_registra_sin_simular_consultas_ni_composicion(entorno, monkeypatch):
    cliente, materiales, _ = entorno

    async def inesperada(*_):
        pytest.fail("El ensamblaje no consulta Materiales")

    monkeypatch.setattr(materiales, "obtener_formula", inesperada)
    cadena = {**CUCHILLA, "tipoProducto": "Cadena"}
    assert cliente.post("/fabricaciones", json=cadena).status_code == 422
    del cadena["formulaId"]
    respuesta = cliente.post("/fabricaciones", json=cadena)
    assert respuesta.status_code == 201
    ruta = "/fabricaciones/" + respuesta.json()["id"]
    assert cliente.get(ruta + "/formula").status_code == 404
    assert cliente.post(ruta + "/validacion").status_code == 409


@pytest.mark.parametrize("referencia", ["X" * 101, "PT-00002\x00"])
def test_registro_rechaza_referencia_incompatible_con_postgres(entorno, referencia):
    cliente, _, sesiones = entorno
    respuesta = cliente.post("/fabricaciones", json={**PAYLOAD, "referenciaProducto": referencia})
    assert respuesta.status_code == 422
    assert respuesta.json()["detail"] == "La referencia de producto no es válida"
    with sesiones() as db:
        assert db.query(FabricacionModel).count() == 0
