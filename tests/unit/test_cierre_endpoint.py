"""HU_CSFAB_02 – pruebas del endpoint de cierre y de sincronización.

Recorren la pila completa (JWT real -> ruta -> servicio -> cliente HTTP real) con un
repositorio en memoria y el módulo de Inventario simulado mediante `httpx.MockTransport`.
"""

import copy
import json
from datetime import UTC, date, datetime, timedelta
from unittest.mock import Mock

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.dependencies import get_fabricacion_service
from app.application.services import fabricacion_service as service_module
from app.core.config import settings
from app.domain.entities.fabricacion import Fabricacion
from app.domain.enums.estados import (
    EstadoFabricacion,
    EstadoSincronizacion,
    TipoProducto,
)
from app.main import app

HOY = date(2026, 10, 20)
ID_ORDEN = "ORD-000001"
CIERRE_OK = {"cantidadProducida": 20, "fechaCierre": "2026-10-20"}

MSG_OK = (
    "Orden cerrada correctamente: inventario de producto terminado actualizado "
    "y materiales descontados"
)
MSG_PENDIENTE = "Orden cerrada; pendiente de sincronización con Inventario"
MSG_SYNC_OK = "Orden sincronizada con Inventario"
MSG_INVENTARIO_CAIDO = "El módulo de Inventario no está disponible por el momento"
MSG_500 = "La operación no pudo completarse, intente nuevamente más tarde"


class RepositorioEnMemoria:
    """Reemplaza FabricacionRepository; guarda copias como lo haría una base de datos."""

    def __init__(self) -> None:
        self.ordenes: dict[str, Fabricacion] = {}

    def save(self, entity: Fabricacion) -> Fabricacion:
        self.ordenes[entity.id] = copy.deepcopy(entity)
        return copy.deepcopy(entity)

    def save_cierre(self, entity: Fabricacion) -> None:
        entity.revision_cierre += 1
        self.save(entity)

    def get(self, fabricacion_id: str) -> Fabricacion | None:
        orden = self.ordenes.get(fabricacion_id)
        return copy.deepcopy(orden) if orden else None


class InventarioSimulado:
    """Simula la API de Inventario (Equipo 4) con existencias que suben y bajan.

    Valida la API key, acepta el ingreso de producto terminado, descuenta las líneas de
    salida (rechazando las que no tienen existencias) y devuelve fichas por código.
    `fallo` permite forzar caídas: recibe la petición y devuelve una respuesta, lanza un
    error o devuelve None para atenderla normalmente.
    """

    def __init__(self) -> None:
        self.peticiones: list[httpx.Request] = []
        self.existencias: dict[str, float] = {
            "PT-00001": 0,
            "MP-00001": 1000,
            "MP-00002": 500,
            "AT-00001": 50,
        }
        self.fallo = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.peticiones.append(request)
        if request.headers.get("X-API-Key") != "clave-de-prueba":
            return httpx.Response(401, json={"codigo": 401, "mensaje": "API Key ausente o inválida"})
        if self.fallo is not None:
            respuesta = self.fallo(request)
            if respuesta is not None:
                return respuesta
        if request.url.path == "/inventario/ingresos/fabricacion":
            return self._ingreso(json.loads(request.read()))
        if request.url.path == "/inventario/salidas/fabricacion":
            return self._salida(json.loads(request.read()))
        if request.url.path.startswith("/inventario/articulos/"):
            codigo = request.url.path.rsplit("/", 1)[-1]
            if codigo not in self.existencias:
                return httpx.Response(404)
            tipos = {"PT": "PRODUCTO_TERMINADO", "MP": "MATERIA_PRIMA", "AT": "ARTICULO_TERCEROS"}
            return httpx.Response(200, json={
                "codigo": codigo, "tipo": tipos[codigo[:2]],
                "existencias": self.existencias[codigo],
                "unidadMedida": "kg" if codigo.startswith("MP") else None,
            })
        return httpx.Response(404)

    def _ingreso(self, cuerpo: dict) -> httpx.Response:
        if cuerpo["codigo"] not in self.existencias:
            return httpx.Response(404, json={"mensaje": "No existe un artículo con ese código"})
        self.existencias[cuerpo["codigo"]] += int(cuerpo["cantidad"])
        return httpx.Response(201, json={"mensaje": f"Ingreso registrado: {cuerpo['cantidad']}"})

    def _salida(self, cuerpo: dict) -> httpx.Response:
        rechazadas = []
        for indice, linea in enumerate(cuerpo["lineas"], start=1):
            if self.existencias.get(linea["codigo"], 0) >= float(linea["cantidad"]):
                self.existencias[linea["codigo"]] -= float(linea["cantidad"])
            else:
                rechazadas.append(f"Línea {indice}: existencias insuficientes")
        if len(rechazadas) == len(cuerpo["lineas"]):
            return httpx.Response(400, json={
                "codigo": 400, "mensaje": "Todas rechazadas", "lineasRechazadas": rechazadas,
            })
        return httpx.Response(201, json={"mensaje": "Salida registrada", "lineasRechazadas": rechazadas})

    def a(self, ruta: str) -> list[httpx.Request]:
        return [peticion for peticion in self.peticiones if peticion.url.path == ruta]

    def cuerpo(self, ruta: str, indice: int = 0) -> dict:
        return json.loads(self.a(ruta)[indice].read())

    def caerse(self, error: Exception) -> None:
        def levantar(request: httpx.Request) -> httpx.Response:
            raise error

        self.fallo = levantar

    def responder_con(self, status: int, **kwargs) -> None:
        self.fallo = lambda request: httpx.Response(status, **kwargs)

    def recuperarse(self) -> None:
        self.fallo = None


INGRESO = "/inventario/ingresos/fabricacion"
SALIDA = "/inventario/salidas/fabricacion"


@pytest.fixture
def entorno(monkeypatch):
    repo = RepositorioEnMemoria()
    inventario = InventarioSimulado()

    monkeypatch.setattr(service_module, "FabricacionRepository", lambda _: repo)
    monkeypatch.setattr(service_module, "_hoy", lambda: HOY)
    monkeypatch.setattr(service_module, "_hoy_inventario", lambda: HOY)
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "inventario_api_key", SecretStr("clave-de-prueba"))
    monkeypatch.setattr(settings, "inventario_producto_por_referencia", {})
    monkeypatch.setattr(settings, "inventario_tercero_por_tipo", {"Motosierra": "AT-00001"})

    cliente_real = httpx.AsyncClient
    transporte = httpx.MockTransport(inventario)
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: cliente_real(transport=transporte, **kwargs),
    )

    service = service_module.FabricacionService(Mock())
    previos = app.dependency_overrides.copy()
    app.dependency_overrides[get_fabricacion_service] = lambda: service

    yield TestClient(app), repo, inventario

    app.dependency_overrides.clear()
    app.dependency_overrides.update(previos)


def token(role: str = "FABRICANTE") -> dict[str, str]:
    codificado = jwt.encode(
        {"sub": "fab-1", "role": role, "exp": datetime.now(UTC) + timedelta(minutes=5)},
        settings.jwt_secret.get_secret_value(), algorithm=settings.jwt_algorithm,
    )
    return {"Authorization": f"Bearer {codificado}"}


def sembrar(
    repo: RepositorioEnMemoria,
    estado: EstadoFabricacion = EstadoFabricacion.EN_PROCESO,
    insumos_terceros: list[dict] | None = None,
) -> Fabricacion:
    orden = Fabricacion(
        referencia_material="PT-00001",
        tipo_producto=TipoProducto.CUCHILLA,
        cantidad=20,
        id=ID_ORDEN,
        estado=estado,
        fabricante_id="fab-1",
        modo_produccion="http",
        insumos_terceros=insumos_terceros or [],
        formula_snapshot={
            "estado": "APROBADA",
            "version": "1",
            "items": [
                {"codigo": "MP-00001", "descripcion": "Acero", "cantidad": 2.5, "unidad": "kg"},
                {"codigo": "MP-00002", "descripcion": "Grasa", "cantidad": 1, "unidad": "kg"},
            ],
        },
    )
    repo.save(orden)
    return orden


def cerrar(cliente, body=CIERRE_OK, headers=None, orden_id=ID_ORDEN):
    return cliente.post(
        f"/fabricaciones/{orden_id}/cierre",
        json=body,
        headers=headers if headers is not None else token(),
    )


def sincronizar(cliente, role="FABRICANTE", orden_id=ID_ORDEN):
    return cliente.post(f"/fabricaciones/{orden_id}/sincronizacion", headers=token(role))


# ------------------------------------------------------------------ cierre: 200


def test_cierre_exitoso_registra_el_producto_terminado_y_descuenta_los_materiales(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)

    response = cerrar(cliente)

    assert response.status_code == 200
    body = response.json()
    assert body["mensaje"] == MSG_OK
    assert body["id"] == ID_ORDEN
    assert body["estado"] == "Cerrada"
    assert body["sincronizacion"] == "Sincronizado"
    assert body["cantidadProducida"] == 20
    assert body["fechaCierre"] == "2026-10-20"
    assert body["fechaRegistro"] is not None

    # 1) Ingreso del producto terminado.
    assert len(inventario.a(INGRESO)) == 1
    assert inventario.a(INGRESO)[0].method == "POST"
    ref_ingreso = inventario.cuerpo(INGRESO)["referenciaFabricacion"]
    ref_salida = inventario.cuerpo(SALIDA)["referenciaFabricacion"]
    assert ref_ingreso.startswith("FI-") and len(ref_ingreso) == 25
    assert ref_salida.startswith("FS-") and len(ref_salida) == 25
    assert ref_ingreso != ref_salida
    assert repo.get(ID_ORDEN).referencia_fabricacion == ID_ORDEN
    assert repo.get(ID_ORDEN).ingreso_inventario["intentos"][0]["referencia"] == ref_ingreso
    assert repo.get(ID_ORDEN).salida_inventario["intentos"][0]["referencia"] == ref_salida
    assert inventario.cuerpo(INGRESO) == {
        "codigo": "PT-00001",
        "cantidad": "20",
        "fecha": "20/10/2026",
        "referenciaFabricacion": ref_ingreso,
    }
    # 2) Descuento de materias primas: cantidad por unidad de la fórmula x cantidad producida.
    assert len(inventario.a(SALIDA)) == 1
    assert inventario.cuerpo(SALIDA) == {
        "referenciaFabricacion": ref_salida,
        "fecha": "20/10/2026",
        "lineas": [
            {"codigo": "MP-00001", "cantidad": "50"},
            {"codigo": "MP-00002", "cantidad": "20"},
        ],
    }
    # Efecto en el inventario: el producto terminado sube y los materiales bajan.
    assert inventario.existencias["PT-00001"] == 20
    assert inventario.existencias["MP-00001"] == 950
    assert inventario.existencias["MP-00002"] == 480

    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert guardada.cantidad_producida == 20
    assert guardada.fecha_cierre == HOY
    assert guardada.inventario_ingreso_confirmado is True
    assert guardada.inventario_salida_pendiente == []
    assert guardada.closed_at is not None


def test_cierre_con_insumos_de_terceros_los_descuenta_tal_como_se_declararon(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo, insumos_terceros=[{"tipo": "Motosierra", "cantidad": 4}])

    response = cerrar(cliente)

    assert response.status_code == 200
    assert response.json()["sincronizacion"] == "Sincronizado"
    assert {"codigo": "AT-00001", "cantidad": "4"} in inventario.cuerpo(SALIDA)["lineas"]
    assert inventario.existencias["AT-00001"] == 46


def test_cierre_con_insumo_de_terceros_desconocido_queda_pendiente_de_sincronizacion(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo, insumos_terceros=[{"tipo": "Inexistente", "cantidad": 4}])

    response = cerrar(cliente)

    assert response.status_code == 200
    assert response.json()["mensaje"] == MSG_PENDIENTE
    assert inventario.existencias["PT-00001"] == 0
    assert inventario.a(SALIDA) == []


def test_cierre_acepta_una_fecha_pasada(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)

    response = cerrar(cliente, {"cantidadProducida": 20, "fechaCierre": "2026-10-01"})

    assert response.status_code == 200
    assert response.json()["fechaCierre"] == "2026-10-01"
    assert inventario.cuerpo(INGRESO)["fecha"] == "01/10/2026"


# ------------------------------------- cierre: Inventario no confirma -> 200 pendiente


@pytest.mark.parametrize(
    "preparar",
    [
        lambda inv: inv.caerse(httpx.ConnectError("sin conexión")),
        lambda inv: inv.caerse(httpx.ReadTimeout("tiempo agotado")),
        lambda inv: inv.responder_con(503),
        lambda inv: inv.responder_con(429, headers={"Retry-After": "30"}),
        lambda inv: inv.responder_con(404, json={"mensaje": "No existe un artículo"}),
        lambda inv: inv.responder_con(500, json={"codigo": 500, "mensaje": "error"}),
    ],
)
def test_cierre_con_inventario_sin_confirmar_queda_cerrada_y_no_sincronizada(entorno, preparar):
    cliente, repo, inventario = entorno
    sembrar(repo)
    preparar(inventario)

    response = cerrar(cliente)

    assert response.status_code == 200
    body = response.json()
    assert body["mensaje"] == MSG_PENDIENTE
    assert body["estado"] == "Cerrada"
    assert body["sincronizacion"] == "No Sincronizado"
    # La información del cierre no se pierde y nada se registró en Inventario.
    assert body["cantidadProducida"] == 20
    assert body["fechaCierre"] == "2026-10-20"
    assert inventario.existencias["PT-00001"] == 0
    assert inventario.existencias["MP-00001"] == 1000
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert guardada.cantidad_producida == 20
    assert guardada.fecha_cierre == HOY


def test_cierre_con_api_key_invalida_deja_la_orden_pendiente(entorno, monkeypatch):
    cliente, repo, inventario = entorno
    sembrar(repo)
    monkeypatch.setattr(settings, "inventario_api_key", SecretStr("otra-clave"))

    response = cerrar(cliente)

    assert response.status_code == 200
    assert response.json()["sincronizacion"] == "No Sincronizado"
    assert inventario.existencias["PT-00001"] == 0


def test_si_cae_el_descuento_el_ingreso_queda_registrado_y_el_reintento_no_lo_duplica(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.fallo = lambda request: (
        httpx.Response(400) if request.url.path == SALIDA else None
    )

    cierre = cerrar(cliente)

    assert cierre.json()["mensaje"] == MSG_PENDIENTE
    assert inventario.existencias["PT-00001"] == 20
    assert inventario.existencias["MP-00001"] == 1000
    assert repo.ordenes[ID_ORDEN].inventario_ingreso_confirmado is True

    inventario.recuperarse()
    reintento = sincronizar(cliente)

    assert reintento.status_code == 200
    assert reintento.json()["mensaje"] == MSG_SYNC_OK
    assert len(inventario.a(INGRESO)) == 1  # el ingreso no se vuelve a enviar
    assert inventario.existencias["PT-00001"] == 20
    assert inventario.existencias["MP-00001"] == 950
    assert inventario.existencias["MP-00002"] == 480
    assert repo.ordenes[ID_ORDEN].sincronizacion == EstadoSincronizacion.SINCRONIZADO


def test_con_un_descuento_rechazado_el_reintento_solo_reenvia_esa_linea(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.existencias["MP-00002"] = 5  # faltan 15 de MP-00002

    cierre = cerrar(cliente)

    assert cierre.json()["mensaje"] == MSG_PENDIENTE
    assert inventario.existencias["MP-00001"] == 950  # la línea aceptada ya se descontó
    assert inventario.existencias["MP-00002"] == 5
    assert repo.ordenes[ID_ORDEN].inventario_salida_pendiente == [
        {"codigo": "MP-00002", "cantidad": "20"}
    ]

    inventario.existencias["MP-00002"] = 100  # llega mercancía
    reintento = sincronizar(cliente)

    assert reintento.status_code == 200
    assert inventario.cuerpo(SALIDA, 1)["lineas"] == [{"codigo": "MP-00002", "cantidad": "20"}]
    assert inventario.existencias["MP-00001"] == 950  # no se descontó dos veces
    assert inventario.existencias["MP-00002"] == 80
    assert inventario.existencias["PT-00001"] == 20
    assert repo.ordenes[ID_ORDEN].sincronizacion == EstadoSincronizacion.SINCRONIZADO


def test_cierre_divide_lotes_y_no_repite_el_lote_confirmado(entorno):
    cliente, repo, inventario = entorno
    orden = sembrar(repo)
    componentes = []
    for numero in range(1, 52):
        codigo = f"MP-{numero:05}"
        inventario.existencias[codigo] = 100
        componentes.append({"codigo": codigo, "descripcion": codigo, "cantidad": 1, "unidad": "kg"})
    orden.formula_snapshot = {"items": componentes}
    repo.save(orden)

    def rechazar_segundo_lote(request):
        if request.url.path == SALIDA and len(inventario.a(SALIDA)) == 2:
            return httpx.Response(400)
        return None

    inventario.fallo = rechazar_segundo_lote
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    assert [len(inventario.cuerpo(SALIDA, i)["lineas"]) for i in range(2)] == [50, 1]
    inventario.recuperarse()

    assert sincronizar(cliente).status_code == 200
    assert inventario.cuerpo(SALIDA, 2)["lineas"] == [{"codigo": "MP-00051", "cantidad": "20"}]
    referencias = [inventario.cuerpo(SALIDA, i)["referenciaFabricacion"] for i in range(3)]
    assert referencias[0] != referencias[1] == referencias[2]
    assert len(inventario.a(INGRESO)) == 1
    assert inventario.existencias["MP-00001"] == inventario.existencias["MP-00051"] == 80


def test_el_cierre_es_irreversible(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    assert cerrar(cliente).status_code == 200

    segundo = cerrar(cliente)

    assert segundo.status_code == 409
    assert segundo.json() == {"detail": "No es posible cerrar la orden en su estado actual"}
    assert len(inventario.a(INGRESO)) == 1
    assert inventario.existencias["PT-00001"] == 20


# ------------------------------------------------------------- cierre: 404 / 409 / 422


def test_cierre_de_orden_inexistente_devuelve_404(entorno):
    cliente, _, inventario = entorno

    response = cerrar(cliente, orden_id="ORD-000999")

    assert response.status_code == 404
    assert response.json() == {"detail": "No se encontró la orden"}
    assert inventario.peticiones == []


def test_cierre_con_id_de_otro_formato_tambien_devuelve_404(entorno):
    cliente, _, _ = entorno

    response = cerrar(cliente, orden_id="no-existe")

    assert response.status_code == 404
    assert response.json() == {"detail": "No se encontró la orden"}


@pytest.mark.parametrize(
    "estado",
    [EstadoFabricacion.REGISTRADA, EstadoFabricacion.VALIDADA, EstadoFabricacion.CERRADA],
)
def test_cierre_de_orden_que_no_esta_en_proceso_devuelve_409(entorno, estado):
    cliente, repo, inventario = entorno
    sembrar(repo, estado=estado)

    response = cerrar(cliente)

    assert response.status_code == 409
    assert response.json() == {"detail": "No es posible cerrar la orden en su estado actual"}
    assert inventario.peticiones == []


@pytest.mark.parametrize(
    ("body", "mensaje"),
    [
        ({"cantidadProducida": 19, "fechaCierre": "2026-10-20"}, "igual a la cantidad"),
        ({"cantidadProducida": 21, "fechaCierre": "2026-10-20"}, "igual a la cantidad"),
        ({"cantidadProducida": 0, "fechaCierre": "2026-10-20"}, "entero mayor que cero"),
        ({"cantidadProducida": -1, "fechaCierre": "2026-10-20"}, "entero mayor que cero"),
        ({"cantidadProducida": 20.5, "fechaCierre": "2026-10-20"}, "entero mayor que cero"),
        ({"cantidadProducida": "20", "fechaCierre": "2026-10-20"}, "entero mayor que cero"),
        ({"fechaCierre": "2026-10-20"}, "Faltan datos obligatorios"),
        ({"cantidadProducida": 20}, "Faltan datos obligatorios"),
        ({"cantidadProducida": 20, "fechaCierre": None}, "Faltan datos obligatorios"),
        ({}, "Faltan datos obligatorios"),
        ({"cantidadProducida": 20, "fechaCierre": "2026-10-21"}, "fecha futura"),
        ({"cantidadProducida": 20, "fechaCierre": "2099-01-01"}, "fecha futura"),
        ({"cantidadProducida": 20, "fechaCierre": "20-10-2026"}, "no es válida"),
    ],
)
def test_cierre_con_datos_invalidos_devuelve_422_y_no_cierra_la_orden(entorno, body, mensaje):
    cliente, repo, inventario = entorno
    sembrar(repo)

    response = cerrar(cliente, body)

    assert response.status_code == 422
    assert mensaje in response.json()["detail"]
    assert inventario.peticiones == []
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.EN_PROCESO
    assert guardada.cantidad_producida is None


def test_mensajes_exactos_de_422(entorno):
    cliente, repo, _ = entorno
    sembrar(repo)

    distinta = cerrar(cliente, {"cantidadProducida": 19, "fechaCierre": "2026-10-20"})
    futura = cerrar(cliente, {"cantidadProducida": 20, "fechaCierre": "2026-10-21"})

    assert distinta.json() == {
        "detail": "La cantidad producida debe ser igual a la cantidad de la orden"
    }
    assert futura.json() == {"detail": "La fecha de cierre no puede ser una fecha futura"}


def test_cierre_sin_body_devuelve_422_de_campos_obligatorios(entorno):
    cliente, repo, _ = entorno
    sembrar(repo)

    response = cliente.post(f"/fabricaciones/{ID_ORDEN}/cierre", headers=token())

    assert response.status_code == 422
    assert response.json()["detail"] == "Faltan datos obligatorios"
    assert [f["campo"] for f in response.json()["faltantes"]] == [
        "cantidadProducida",
        "fechaCierre",
    ]


# ---------------------------------------------------------------- cierre: 401 / 403 / 500


def test_cierre_sin_credenciales_devuelve_401(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)

    response = cliente.post(f"/fabricaciones/{ID_ORDEN}/cierre", json=CIERRE_OK)

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}
    assert inventario.peticiones == []


def test_cierre_con_token_invalido_devuelve_401(entorno):
    cliente, repo, _ = entorno
    sembrar(repo)

    response = cerrar(cliente, headers={"Authorization": "Bearer abc.def.ghi"})

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}


@pytest.mark.parametrize("role", ["GERENTE_FABRICACION", "ENCARGADO_ENSAMBLAJE", "OTRO"])
def test_cierre_con_rol_sin_permiso_devuelve_403(entorno, role):
    cliente, repo, inventario = entorno
    sembrar(repo)

    response = cerrar(cliente, headers=token(role))

    assert response.status_code == 403
    assert response.json() == {"detail": "No tiene autorización para realizar esta operación"}
    assert inventario.peticiones == []
    assert repo.ordenes[ID_ORDEN].estado == EstadoFabricacion.EN_PROCESO


def test_cierre_con_error_inesperado_devuelve_500_sin_perder_el_cierre(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.caerse(RuntimeError("fallo inesperado"))

    response = cerrar(cliente)

    assert response.status_code == 500
    assert response.json() == {"detail": MSG_500}
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert guardada.cantidad_producida == 20


# -------------------------------------------------------------------- sincronización


def sembrar_no_sincronizada(entorno) -> None:
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.caerse(httpx.ConnectError("sin conexión"))
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    inventario.peticiones.clear()


@pytest.mark.parametrize("role", ["ENCARGADO_ENSAMBLAJE", "GERENTE_FABRICACION", "FABRICANTE"])
def test_sincronizacion_exitosa_devuelve_200_para_cada_rol_autorizado(entorno, role):
    cliente, repo, inventario = entorno
    sembrar_no_sincronizada(entorno)
    inventario.recuperarse()

    response = sincronizar(cliente, role)

    assert response.status_code == 200
    cuerpo = response.json()
    assert {campo: cuerpo[campo] for campo in ("mensaje", "id", "estado", "sincronizacion")} == {
        "mensaje": MSG_SYNC_OK,
        "id": ID_ORDEN,
        "estado": "Cerrada",
        "sincronizacion": "Sincronizado",
    }
    assert cuerpo["cantidad"] == cuerpo["cantidadProducida"] == 20
    assert cuerpo["fechaCierre"] == "2026-10-20"
    assert cuerpo["fechaRegistro"] == cuerpo["closed_at"]
    # El reintento reenvía exactamente el cierre guardado.
    assert inventario.cuerpo(INGRESO)["cantidad"] == "20"
    assert inventario.cuerpo(INGRESO)["fecha"] == "20/10/2026"
    assert inventario.existencias["PT-00001"] == 20
    assert inventario.existencias["MP-00001"] == 950
    assert repo.ordenes[ID_ORDEN].sincronizacion == EstadoSincronizacion.SINCRONIZADO


def test_sincronizacion_con_inventario_caido_devuelve_503_y_conserva_el_cierre(entorno):
    cliente, repo, _ = entorno
    sembrar_no_sincronizada(entorno)

    response = sincronizar(cliente)

    assert response.status_code == 503
    assert response.json() == {"detail": MSG_INVENTARIO_CAIDO}
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert guardada.cantidad_producida == 20
    assert guardada.sync_attempts == 2


def test_sincronizacion_con_inventario_que_rechaza_devuelve_503(entorno):
    cliente, _, inventario = entorno
    sembrar_no_sincronizada(entorno)
    inventario.responder_con(404, json={"mensaje": "No existe un artículo con ese código"})

    response = sincronizar(cliente)

    assert response.status_code == 503
    assert response.json() == {"detail": MSG_INVENTARIO_CAIDO}


def test_sincronizacion_se_puede_reintentar_hasta_que_inventario_responda(entorno):
    cliente, repo, inventario = entorno
    sembrar_no_sincronizada(entorno)

    assert sincronizar(cliente).status_code == 503
    inventario.recuperarse()
    assert sincronizar(cliente).status_code == 200

    assert repo.ordenes[ID_ORDEN].sync_attempts == 3
    assert repo.ordenes[ID_ORDEN].sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert inventario.existencias["PT-00001"] == 20


def test_sincronizacion_de_orden_inexistente_devuelve_404(entorno):
    cliente, _, inventario = entorno

    response = sincronizar(cliente, orden_id="ORD-000999")

    assert response.status_code == 404
    assert response.json() == {"detail": "Fabricación no encontrada"}
    assert inventario.peticiones == []


def test_sincronizacion_de_orden_ya_sincronizada_devuelve_409(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    assert cerrar(cliente).status_code == 200
    inventario.peticiones.clear()

    response = sincronizar(cliente)

    assert response.status_code == 409
    assert response.json() == {"detail": "La orden no requiere sincronización"}
    assert inventario.peticiones == []


def test_sincronizacion_de_orden_aun_no_cerrada_devuelve_409(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)

    response = sincronizar(cliente)

    assert response.status_code == 409
    assert response.json() == {"detail": "La orden aún no ha sido cerrada"}
    assert inventario.peticiones == []


def test_sincronizacion_sin_credenciales_devuelve_401(entorno):
    cliente, _, _ = entorno

    response = cliente.post(f"/fabricaciones/{ID_ORDEN}/sincronizacion")

    assert response.status_code == 401
    assert response.json() == {"detail": "Acceso no autorizado"}


def test_sincronizacion_con_rol_desconocido_devuelve_403(entorno):
    cliente, _, _ = entorno

    response = sincronizar(cliente, role="OTRO")

    assert response.status_code == 403
    assert response.json() == {"detail": "No tiene autorización para realizar esta operación"}


def test_sincronizacion_con_error_inesperado_devuelve_500(entorno):
    cliente, repo, inventario = entorno
    sembrar_no_sincronizada(entorno)
    inventario.caerse(RuntimeError("fallo inesperado"))

    response = sincronizar(cliente)

    assert response.status_code == 500
    assert response.json() == {"detail": MSG_500}
    assert repo.ordenes[ID_ORDEN].cantidad_producida == 20


def test_fecha_de_registro_es_la_del_servidor(entorno):
    cliente, repo, _ = entorno
    sembrar(repo)
    antes = datetime.now(UTC)

    cerrar(cliente)

    registro = repo.ordenes[ID_ORDEN].closed_at
    assert registro is not None
    assert registro >= antes

@pytest.mark.parametrize("ruta", [INGRESO, SALIDA])
def test_respuesta_perdida_despues_de_aplicar_movimiento_no_permite_reenvio(entorno, ruta):
    cliente, repo, inventario = entorno
    sembrar(repo)

    def aplicar_y_perder_respuesta(request):
        if request.url.path == ruta:
            aplicar = inventario._ingreso if ruta == INGRESO else inventario._salida
            assert aplicar(json.loads(request.read())).status_code == 201
            raise httpx.ReadTimeout("El movimiento se aplico", request=request)

    inventario.fallo = aplicar_y_perder_respuesta
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    inventario.recuperarse()
    assert sincronizar(cliente).status_code == 503
    orden = repo.ordenes[ID_ORDEN]
    evidencia = orden.ingreso_inventario if ruta == INGRESO else orden.salida_inventario
    assert evidencia["estado"] == "incierto"
    assert evidencia["intentos"][-1]["error"] == "ReadTimeout"
    assert orden.sync_attempts == 1
    assert len(inventario.a(INGRESO)) == 1
    assert len(inventario.a(SALIDA)) == (1 if ruta == SALIDA else 0)
    assert inventario.existencias["PT-00001"] == 20
    assert inventario.existencias["MP-00001"] == (950 if ruta == SALIDA else 1000)


def test_cierre_historico_con_fecha_y_referencia_sin_movimientos_no_se_reenvia(entorno):
    cliente, repo, inventario = entorno
    orden = sembrar(repo, EstadoFabricacion.CERRADA)
    orden.fecha_cierre = HOY
    orden.referencia_fabricacion = ID_ORDEN
    orden.cantidad_producida = orden.cantidad
    orden.sincronizacion = EstadoSincronizacion.NO_SINCRONIZADO
    repo.save(orden)

    respuesta = sincronizar(cliente)
    assert respuesta.status_code == 503
    assert respuesta.json()["detail"] == MSG_INVENTARIO_CAIDO
    assert "conciliaci" in respuesta.json()["motivo"]
    assert not inventario.peticiones
    assert repo.ordenes[ID_ORDEN].sync_attempts == 0


def test_rechazo_explicito_conserva_evidencia_tras_resincronizar(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.existencias["MP-00002"] = 0
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    salida = repo.ordenes[ID_ORDEN].salida_inventario
    assert salida["estado"] == "rechazado"
    assert salida["intentos"][0]["confirmadas"] == [{"codigo": "MP-00001", "cantidad": "50"}]
    assert salida["intentos"][0]["rechazadas"] == [{"codigo": "MP-00002", "cantidad": "20"}]
    inventario.existencias["MP-00002"] = 100

    assert sincronizar(cliente).status_code == 200
    salida = repo.ordenes[ID_ORDEN].salida_inventario
    assert salida["estado"] == "confirmado"
    assert salida["intentos"][0]["lineasRechazadas"] == ["Línea 2: existencias insuficientes"]
    assert salida["intentos"][1]["lineas"] == salida["intentos"][0]["rechazadas"]
    assert len(inventario.a(INGRESO)) == 1
    assert inventario.existencias["MP-00001"] == 950


def test_reintento_en_modo_distinto_no_reinterpreta_confirmaciones(entorno, monkeypatch):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.existencias["MP-00002"] = 0
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    monkeypatch.setattr(settings, "external_mode", "mock")

    assert sincronizar(cliente).status_code == 503
    assert repo.ordenes[ID_ORDEN].sync_attempts == 1
    assert repo.ordenes[ID_ORDEN].salida_inventario["estado"] == "rechazado"
    assert len(inventario.a(SALIDA)) == 1


@pytest.mark.parametrize(("status", "cuerpo", "error"), [
    (503, {}, "HTTPStatusError"),
    (201, {"lineasRechazadas": ["No se identifica la linea"]}, "ValueError"),
])
def test_salida_sin_confirmacion_conserva_el_lote_y_no_reenvia(entorno, status, cuerpo, error):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.fallo = lambda request: (
        httpx.Response(status, json=cuerpo) if request.url.path == SALIDA else None
    )
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    inventario.recuperarse()
    assert sincronizar(cliente).status_code == 503

    orden = repo.ordenes[ID_ORDEN]
    intento = orden.salida_inventario["intentos"][-1]
    assert intento["estado"] == "incierto"
    assert intento["lineas"] == inventario.cuerpo(SALIDA)["lineas"]
    assert intento["error"] == error
    if status == 503:
        assert intento["codigoHttp"] == 503
    assert len(inventario.a(INGRESO)) == len(inventario.a(SALIDA)) == 1


@pytest.mark.parametrize("modo", [None, "mock"])
def test_http_bloquea_cierre_sin_evidencia_de_produccion_http(entorno, modo):
    cliente, repo, inventario = entorno
    orden = sembrar(repo)
    orden.modo_produccion = modo
    repo.save(orden)
    respuesta = cerrar(cliente)
    assert respuesta.status_code == 409
    assert "conciliaci" in respuesta.json()["detail"]
    assert repo.get(ID_ORDEN).estado == EstadoFabricacion.EN_PROCESO
    assert not inventario.peticiones


@pytest.mark.parametrize("modo", [None, "mock"])
def test_http_bloquea_reintento_sin_evidencia_de_produccion_http(entorno, modo):
    cliente, repo, inventario = entorno
    sembrar_no_sincronizada(entorno)
    orden = repo.get(ID_ORDEN)
    orden.modo_produccion = modo
    repo.save(orden)
    inventario.recuperarse()
    respuesta = sincronizar(cliente)
    assert respuesta.status_code == 503
    assert "conciliaci" in respuesta.json()["motivo"]
    assert repo.get(ID_ORDEN).sync_attempts == 1
    assert not inventario.peticiones


@pytest.mark.parametrize("antiguedad", [30, 31, -1])
def test_ventana_de_ingreso_se_evalua_en_bogota_sin_impedir_cierre_local(entorno, antiguedad, monkeypatch):
    cliente, repo, inventario = entorno
    sembrar(repo)
    fecha = HOY - timedelta(days=antiguedad)
    monkeypatch.setattr(service_module, "_hoy", lambda: max(fecha, HOY))
    respuesta = cerrar(cliente, {**CIERRE_OK, "fechaCierre": fecha.isoformat()})
    assert respuesta.status_code == 200
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.fecha_cierre == fecha
    if antiguedad == 30:
        assert guardada.sincronizacion == EstadoSincronizacion.SINCRONIZADO
        assert inventario.cuerpo(INGRESO)["fecha"] == fecha.strftime("%d/%m/%Y")
    else:
        assert guardada.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
        assert "ventana" in guardada.ingreso_inventario["preparacion"]["motivo"]
        assert not inventario.peticiones


def test_reintento_de_salida_con_ingreso_confirmado_respeta_fecha_original(entorno, monkeypatch):
    cliente, repo, inventario = entorno
    sembrar(repo)
    inventario.existencias["MP-00002"] = 0
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    monkeypatch.setattr(service_module, "_hoy_inventario", lambda: HOY + timedelta(days=31))
    inventario.existencias["MP-00002"] = 100
    assert sincronizar(cliente).status_code == 200
    assert len(inventario.a(INGRESO)) == 1
    assert inventario.cuerpo(SALIDA, 1)["fecha"] == HOY.strftime("%d/%m/%Y")


@pytest.mark.parametrize("fase", ["consulta", "ingreso", "salida"])
def test_429_preserva_retry_after_y_no_dispara_reintentos_de_escritura(entorno, fase):
    cliente, repo, inventario = entorno
    sembrar(repo)

    def limitar(request):
        if (
            (fase == "consulta" and request.method == "GET")
            or (fase == "ingreso" and request.url.path == INGRESO)
            or (fase == "salida" and request.url.path == SALIDA)
        ):
            return httpx.Response(429, headers={"Retry-After": "30"})
        return None

    inventario.fallo = limitar
    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    orden = repo.ordenes[ID_ORDEN]
    if fase == "consulta":
        evidencia = orden.ingreso_inventario["preparacion"]
    else:
        movimiento = orden.ingreso_inventario if fase == "ingreso" else orden.salida_inventario
        assert movimiento["estado"] == "incierto"
        evidencia = movimiento["intentos"][-1]
    assert evidencia["codigoHttp"] == 429
    assert evidencia["retryAfter"] == "30"
    inventario.recuperarse()
    peticiones_antes = len(inventario.peticiones)
    reintento = sincronizar(cliente)
    if fase == "consulta":
        assert reintento.status_code == 200
    else:
        assert reintento.status_code == 503
        assert len(inventario.peticiones) == peticiones_antes

def test_reintento_parcial_no_mezcla_lineas_del_lote_siguiente(entorno):
    cliente, repo, inventario = entorno
    orden = sembrar(repo)
    componentes = []
    for numero in range(1, 52):
        codigo = f"MP-{numero:05d}"
        componentes.append({"codigo": codigo, "descripcion": codigo, "cantidad": 1, "unidad": "kg"})
        inventario.existencias[codigo] = 0 if numero == 1 else 100
    orden.formula_snapshot = {"items": componentes}
    repo.save(orden)

    assert cerrar(cliente).json()["sincronizacion"] == "No Sincronizado"
    primer_lote = inventario.cuerpo(SALIDA)
    assert len(primer_lote["lineas"]) == 50
    inventario.existencias["MP-00001"] = 100
    assert sincronizar(cliente).status_code == 200
    reintento, ultimo = (inventario.cuerpo(SALIDA, i) for i in (1, 2))
    assert reintento["lineas"] == [{"codigo": "MP-00001", "cantidad": "20"}]
    assert reintento["referenciaFabricacion"] == primer_lote["referenciaFabricacion"]
    assert ultimo["lineas"] == [{"codigo": "MP-00051", "cantidad": "20"}]
    assert ultimo["referenciaFabricacion"] != reintento["referenciaFabricacion"]
