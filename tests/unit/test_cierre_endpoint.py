"""HU_CSFAB_02 – pruebas del endpoint de cierre y de sincronización.

Recorren la pila completa (JWT real -> ruta -> servicio -> cliente HTTP real) con un
repositorio en memoria y el módulo de Inventario simulado mediante `httpx.MockTransport`.
"""

import copy
import json
from datetime import UTC, date, datetime
from unittest.mock import Mock

import httpx
import jwt
import pytest
from fastapi.testclient import TestClient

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

    def get(self, fabricacion_id: str) -> Fabricacion | None:
        orden = self.ordenes.get(fabricacion_id)
        return copy.deepcopy(orden) if orden else None


class InventarioSimulado:
    """Registra cada petición que recibe y responde según `respuesta`."""

    def __init__(self) -> None:
        self.peticiones: list[httpx.Request] = []
        self.respuesta = lambda request: httpx.Response(201, json={"confirmado": True})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.peticiones.append(request)
        return self.respuesta(request)

    def cuerpo(self, indice: int = 0) -> dict:
        return json.loads(self.peticiones[indice].read())

    def responder_con(self, status: int, **kwargs) -> None:
        self.respuesta = lambda request: httpx.Response(status, **kwargs)

    def caerse(self, error: Exception) -> None:
        def levantar(request: httpx.Request) -> httpx.Response:
            raise error

        self.respuesta = levantar


@pytest.fixture
def entorno(monkeypatch):
    repo = RepositorioEnMemoria()
    inventario = InventarioSimulado()

    monkeypatch.setattr(service_module, "FabricacionRepository", lambda _: repo)
    monkeypatch.setattr(service_module, "_hoy", lambda: HOY)
    monkeypatch.setattr(settings, "external_mode", "http")
    monkeypatch.setattr(settings, "inventario_api_key", "clave-de-prueba")
    monkeypatch.setattr(settings, "inventario_api_key_header", "X-API-Key")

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
        {"sub": "fab-1", "role": role}, settings.jwt_secret, algorithm=settings.jwt_algorithm
    )
    return {"Authorization": f"Bearer {codificado}"}


def sembrar(
    repo: RepositorioEnMemoria,
    estado: EstadoFabricacion = EstadoFabricacion.EN_PROCESO,
    insumos_terceros: list[dict] | None = None,
) -> Fabricacion:
    orden = Fabricacion(
        referencia_material="CAD-3/8-050",
        tipo_producto=TipoProducto.CADENA,
        cantidad=20,
        id=ID_ORDEN,
        estado=estado,
        fabricante_id="fab-1",
        insumos_terceros=insumos_terceros or [],
        formula_snapshot={"estado": "APROBADA", "version": "1", "items": []},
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


def test_cierre_exitoso_registra_producto_terminado_y_descuenta_en_inventario(entorno):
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

    # Una única llamada a POST /inventario con el producto terminado (Inventario calcula
    # los descuentos de materia prima a partir de la fórmula del producto).
    assert len(inventario.peticiones) == 1
    peticion = inventario.peticiones[0]
    assert (peticion.method, peticion.url.path) == ("POST", "/inventario")
    assert peticion.headers["X-API-Key"] == "clave-de-prueba"
    assert inventario.cuerpo() == {
        "referenciaFabricacion": ID_ORDEN,
        "tipoProducto": "Cadena",
        "referenciaProducto": "CAD-3/8-050",
        "cantidad": 20,
        "fecha": "2026-10-20",
        "insumosTerceros": [],
    }

    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.SINCRONIZADO
    assert guardada.cantidad_producida == 20
    assert guardada.fecha_cierre == HOY
    assert guardada.closed_at is not None


def test_cierre_con_insumos_de_terceros_los_reporta_para_su_descuento(entorno):
    cliente, repo, inventario = entorno
    insumos = [{"tipo": "Motosierra", "cantidad": 20}]
    sembrar(repo, insumos_terceros=insumos)

    response = cerrar(cliente)

    assert response.status_code == 200
    assert inventario.cuerpo()["insumosTerceros"] == insumos


def test_cierre_acepta_una_fecha_pasada(entorno):
    cliente, repo, _ = entorno
    sembrar(repo)

    response = cerrar(cliente, {"cantidadProducida": 20, "fechaCierre": "2026-10-01"})

    assert response.status_code == 200
    assert response.json()["fechaCierre"] == "2026-10-01"


# ------------------------------------- cierre: Inventario no confirma -> 200 pendiente


@pytest.mark.parametrize(
    "preparar",
    [
        lambda inv: inv.caerse(httpx.ConnectError("sin conexión")),
        lambda inv: inv.caerse(httpx.ReadTimeout("tiempo agotado")),
        lambda inv: inv.responder_con(503),
        lambda inv: inv.responder_con(500),
        lambda inv: inv.responder_con(422, json={"detail": "rechazado"}),
        lambda inv: inv.responder_con(201, json={"errores": ["MP-1 sin existencias"]}),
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
    # La información del cierre no se pierde.
    assert body["cantidadProducida"] == 20
    assert body["fechaCierre"] == "2026-10-20"
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert guardada.cantidad_producida == 20
    assert guardada.fecha_cierre == HOY


def test_el_cierre_es_irreversible(entorno):
    cliente, repo, inventario = entorno
    sembrar(repo)
    assert cerrar(cliente).status_code == 200

    segundo = cerrar(cliente)

    assert segundo.status_code == 409
    assert segundo.json() == {"detail": "No es posible cerrar la orden en su estado actual"}
    assert len(inventario.peticiones) == 1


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
    assert guardada.sincronizacion == EstadoSincronizacion.PENDIENTE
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
    inventario.responder_con(201, json={"confirmado": True})

    response = sincronizar(cliente, role)

    assert response.status_code == 200
    assert response.json() == {
        "mensaje": MSG_SYNC_OK,
        "id": ID_ORDEN,
        "estado": "Cerrada",
        "sincronizacion": "Sincronizado",
    }
    assert len(inventario.peticiones) == 1
    # El reintento reenvía exactamente el cierre guardado.
    assert inventario.cuerpo()["cantidad"] == 20
    assert inventario.cuerpo()["fecha"] == "2026-10-20"
    assert repo.ordenes[ID_ORDEN].sincronizacion == EstadoSincronizacion.SINCRONIZADO


def test_sincronizacion_con_inventario_caido_devuelve_503_y_conserva_el_cierre(entorno):
    cliente, repo, inventario = entorno
    sembrar_no_sincronizada(entorno)

    response = sincronizar(cliente)

    assert response.status_code == 503
    assert response.json() == {"detail": MSG_INVENTARIO_CAIDO}
    guardada = repo.ordenes[ID_ORDEN]
    assert guardada.estado == EstadoFabricacion.CERRADA
    assert guardada.sincronizacion == EstadoSincronizacion.NO_SINCRONIZADO
    assert guardada.cantidad_producida == 20
    assert guardada.sync_attempts == 2


def test_sincronizacion_con_inventario_que_no_confirma_devuelve_503(entorno):
    cliente, _, inventario = entorno
    sembrar_no_sincronizada(entorno)
    inventario.responder_con(201, json={"confirmado": False})

    response = sincronizar(cliente)

    assert response.status_code == 503
    assert response.json() == {"detail": MSG_INVENTARIO_CAIDO}


def test_sincronizacion_se_puede_reintentar_hasta_que_inventario_responda(entorno):
    cliente, repo, inventario = entorno
    sembrar_no_sincronizada(entorno)

    assert sincronizar(cliente).status_code == 503
    inventario.responder_con(201, json={})
    assert sincronizar(cliente).status_code == 200

    assert repo.ordenes[ID_ORDEN].sync_attempts == 3
    assert repo.ordenes[ID_ORDEN].sincronizacion == EstadoSincronizacion.SINCRONIZADO


def test_sincronizacion_de_orden_inexistente_devuelve_404(entorno):
    cliente, _, inventario = entorno

    response = sincronizar(cliente, orden_id="ORD-000999")

    assert response.status_code == 404
    assert response.json() == {"detail": "No se encontró la orden"}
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
