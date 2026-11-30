from datetime import UTC, datetime
from decimal import Decimal

import httpx

from app.core.config import settings


class InventarioClient:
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

    async def descontar(
        self,
        referencia_fabricacion: str,
        formula: dict | None,
        cantidad: int,
    ) -> None:
        if settings.external_mode == "mock":
            return
        if not 1 <= len(referencia_fabricacion) <= 30:
            raise ValueError("La referencia de fabricación debe tener 1 a 30 caracteres")
        if not isinstance(formula, dict):
            raise TypeError("No hay una fórmula disponible para registrar la salida")
        items = formula.get("items")
        if not isinstance(items, list):
            raise TypeError("La fórmula debe contener una lista de artículos")
        if not 1 <= len(items) <= 50:
            raise ValueError("La fórmula debe contener entre 1 y 50 artículos")

        articulos = []
        for item in items:
            if not isinstance(item, dict):
                raise TypeError("La fórmula contiene un artículo inválido")
            codigo = item.get("codigo")
            cantidad_por_unidad = item.get("cantidad")
            if (
                not isinstance(codigo, str)
                or not codigo.strip()
                or isinstance(cantidad_por_unidad, bool)
                or not isinstance(cantidad_por_unidad, (int, float))
                or cantidad_por_unidad <= 0
            ):
                raise ValueError("La fórmula contiene un artículo inválido")
            cantidad_total = Decimal(str(cantidad_por_unidad)) * cantidad
            if not cantidad_total.is_finite() or cantidad_total <= 0:
                raise ValueError("La fórmula contiene una cantidad inválida")
            articulos.append(
                {
                    "codigo": codigo,
                    "cantidad": (
                        int(cantidad_total)
                        if cantidad_total == cantidad_total.to_integral_value()
                        else float(cantidad_total)
                    ),
                }
            )

        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.post(
                f"{settings.inventario_base_url}/inventario/salidas/fabricacion",
                json={
                    "referenciaFabricacion": referencia_fabricacion,
                    "fecha": datetime.now(UTC).date().isoformat(),
                    "articulos": articulos,
                },
            )
            response.raise_for_status()
            if response.status_code != 201:
                raise httpx.HTTPStatusError(
                    "Inventario no confirmó la salida de fabricación",
                    request=response.request,
                    response=response,
                )
