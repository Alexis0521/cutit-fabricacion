from datetime import date
from typing import Any

import httpx

from app.core.config import settings


class InventarioNoConfirmoError(Exception):
    """Inventario respondió, pero no confirmó todas las operaciones del cierre."""


class InventarioClient:
    @staticmethod
    def _headers() -> dict[str, str]:
        if not settings.inventario_api_key:
            return {}
        return {settings.inventario_api_key_header: settings.inventario_api_key}

    async def consultar_disponibilidad(self, codigo_material: str) -> dict:
        if settings.external_mode == "mock":
            return {
                "disponible": 10000,
                "unidadMedida": "g",
            }

        async with httpx.AsyncClient(
            timeout=settings.external_timeout_seconds
        ) as client:
            coincidencias: list[dict[str, object]] = []
            for endpoint in (
                "materias-primas",
                "articulos-terceros",
            ):
                response = await client.get(
                    f"{settings.inventario_base_url}/inventario/{endpoint}",
                    params={"Buscar": codigo_material},
                    headers=self._headers(),
                )
                response.raise_for_status()
                articulos = response.json()
                if not isinstance(articulos, list):
                    raise TypeError(
                        "Inventario devolvió una lista de artículos inválida"
                    )
                coincidencias.extend(
                    articulo
                    for articulo in articulos
                    if isinstance(articulo, dict)
                    and articulo.get("codigo") == codigo_material
                )

        if len(coincidencias) > 1:
            raise ValueError(
                "El código aparece en más de un tipo de artículo de Inventario"
            )
        if not coincidencias:
            return {"disponible": 0}

        articulo = coincidencias[0]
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

    async def registrar_cierre_fabricacion(
        self,
        referencia_fabricacion: str,
        tipo_producto: str,
        referencia_producto: str,
        cantidad_producida: int,
        fecha_cierre: date,
        insumos_terceros: list[dict[str, Any]],
    ) -> None:
        """POST /inventario: ingreso de producto terminado + descuentos (los calcula Inventario).

        Termina sin error solo si Inventario confirma. En cualquier otro caso lanza
        `httpx.HTTPError` (sin conexión, timeout, 4xx/5xx) o `InventarioNoConfirmoError`.
        """
        if settings.external_mode == "mock":
            return

        payload: dict[str, Any] = {
            "referenciaFabricacion": referencia_fabricacion,
            "tipoProducto": tipo_producto,
            "referenciaProducto": referencia_producto,
            "cantidad": cantidad_producida,
            "fecha": fecha_cierre.isoformat(),
            "insumosTerceros": insumos_terceros,
        }
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.post(
                f"{settings.inventario_base_url}/inventario",
                json=payload,
                headers=self._headers(),
            )
        response.raise_for_status()
        self._verificar_confirmacion(response)

    @staticmethod
    def _verificar_confirmacion(response: httpx.Response) -> None:
        """Valida la respuesta de Inventario (criterio 21).

        AJUSTAR contra el OpenAPI real de POST /inventario: hoy se exige 200/201 y que
        el cuerpo, si es un objeto JSON, no reporte `errores` ni `confirmado: false`.
        """
        if response.status_code not in (200, 201):
            raise InventarioNoConfirmoError(
                f"Inventario respondió {response.status_code} y no confirmó el cierre"
            )
        try:
            cuerpo = response.json()
        except ValueError:
            return
        if isinstance(cuerpo, dict) and (
            cuerpo.get("errores") or cuerpo.get("confirmado") is False
        ):
            raise InventarioNoConfirmoError("Inventario reportó operaciones sin confirmar")
