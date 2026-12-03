import re
from datetime import date
from typing import Any
from urllib.parse import quote

import httpx

from app.core.config import settings

FORMATO_FECHA_INVENTARIO = "%d/%m/%Y"
_CODIGO_ARTICULO_TERCEROS = re.compile(r"AT-[0-9]{5}")


class InventarioNoConfirmoError(Exception):
    """Inventario respondió, pero no confirmó (o no se pudo interpretar) la operación."""


class InventarioClient:
    """Cliente de la API de Inventario (Equipo 4). Autenticación: cabecera X-API-Key."""

    @staticmethod
    def _headers() -> dict[str, str]:
        if not settings.inventario_api_key:
            return {}
        return {settings.inventario_api_key_header: settings.inventario_api_key}

    @staticmethod
    def _fecha(fecha: date) -> str:
        return fecha.strftime(FORMATO_FECHA_INVENTARIO)

    @staticmethod
    def _exigir_creado(response: httpx.Response) -> None:
        if response.status_code not in (200, 201):
            raise InventarioNoConfirmoError(
                f"Inventario respondió {response.status_code} y no confirmó la operación"
            )

    @staticmethod
    def _json(response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            return None

    async def consultar_disponibilidad(self, codigo_material: str) -> dict:
        """GET /inventario/articulos/{codigo}. 404 (sin cuerpo) si el artículo no existe."""
        if settings.external_mode == "mock":
            return {
                "disponible": 10000,
                "unidadMedida": "g",
            }

        codigo = quote(codigo_material, safe="")
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.get(
                f"{settings.inventario_base_url}/inventario/articulos/{codigo}",
                headers=self._headers(),
            )
        response.raise_for_status()
        articulo = response.json()
        if not isinstance(articulo, dict):
            raise TypeError("Inventario devolvió un artículo inválido")

        existencias = articulo.get("existencias")
        if (
            isinstance(existencias, bool)
            or not isinstance(existencias, (int, float))
            or existencias < 0
        ):
            raise ValueError("Inventario devolvió existencias inválidas")
        resultado: dict[str, int | float | str] = {"disponible": existencias}
        unidad = articulo.get("unidadMedida")
        if unidad is not None:
            if not isinstance(unidad, str) or not unidad.strip():
                raise ValueError("Inventario devolvió una unidad inválida")
            resultado["unidadMedida"] = unidad
        return resultado

    async def registrar_ingreso_fabricacion(
        self,
        referencia_fabricacion: str,
        codigo_producto: str,
        cantidad: int,
        fecha: date,
    ) -> None:
        """POST /inventario/ingresos/fabricacion: suma las unidades del producto terminado.

        Sin error solo si Inventario confirma (201). Si no, lanza `httpx.HTTPError`
        (sin conexión, timeout, 4xx/5xx) o `InventarioNoConfirmoError`.
        """
        if settings.external_mode == "mock":
            return

        payload = {
            "codigo": codigo_producto,
            "cantidad": cantidad,
            "fecha": self._fecha(fecha),
            "referenciaFabricacion": referencia_fabricacion,
        }
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.post(
                f"{settings.inventario_base_url}/inventario/ingresos/fabricacion",
                json=payload,
                headers=self._headers(),
            )
        response.raise_for_status()
        self._exigir_creado(response)

    async def registrar_salida_fabricacion(
        self,
        referencia_fabricacion: str,
        fecha: date,
        lineas: list[dict[str, Any]],
    ) -> list[str]:
        """POST /inventario/salidas/fabricacion: descuenta insumos (1 a 50 líneas).

        Devuelve `lineasRechazadas` (vacía si Inventario aceptó todas). Si no responde o
        rechaza toda la solicitud lanza `httpx.HTTPError` / `InventarioNoConfirmoError`.
        """
        if settings.external_mode == "mock":
            return []

        payload = {
            "referenciaFabricacion": referencia_fabricacion,
            "fecha": self._fecha(fecha),
            "lineas": lineas,
        }
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.post(
                f"{settings.inventario_base_url}/inventario/salidas/fabricacion",
                json=payload,
                headers=self._headers(),
            )
        response.raise_for_status()
        self._exigir_creado(response)

        cuerpo = self._json(response)
        rechazadas = cuerpo.get("lineasRechazadas") if isinstance(cuerpo, dict) else None
        if not isinstance(rechazadas, list):
            return []
        return [str(linea) for linea in rechazadas]

    async def resolver_codigo_articulo_tercero(self, nombre: str) -> str:
        """Código AT-00000 de un artículo de terceros declarado por su nombre.

        Si `nombre` ya es un código AT-00000 se usa tal cual; si no, se busca en
        GET /inventario/existencias y se exige una única coincidencia exacta de nombre.
        """
        if settings.external_mode == "mock":
            return "AT-00001"
        if _CODIGO_ARTICULO_TERCEROS.fullmatch(nombre):
            return nombre

        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.get(
                f"{settings.inventario_base_url}/inventario/existencias",
                params={"criterio": nombre},
                headers=self._headers(),
            )
        response.raise_for_status()
        cuerpo = self._json(response)
        articulos = cuerpo.get("articulos") if isinstance(cuerpo, dict) else None
        coincidencias = [
            articulo["codigo"]
            for articulo in (articulos if isinstance(articulos, list) else [])
            if isinstance(articulo, dict)
            and isinstance(articulo.get("codigo"), str)
            and _CODIGO_ARTICULO_TERCEROS.fullmatch(articulo["codigo"])
            and str(articulo.get("nombre", "")).strip().casefold() == nombre.strip().casefold()
        ]
        if len(coincidencias) != 1:
            raise InventarioNoConfirmoError(
                f"No se pudo identificar el artículo de terceros '{nombre}' en Inventario"
            )
        return str(coincidencias[0])
