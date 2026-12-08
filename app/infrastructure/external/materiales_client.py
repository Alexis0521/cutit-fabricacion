from decimal import Decimal
from urllib.parse import quote

import httpx

from app.core.config import settings


class MaterialesClient:
    async def obtener_material(self, material_id: str) -> dict:
        if settings.external_mode == "mock":
            return {"id": material_id, "estado": "ACTIVO"}
        material = await self._get(f"/materiales/{quote(material_id, safe='')}")
        if material.get("materialId") != material_id:
            raise TypeError("Materiales devolvió un identificador de material inválido")
        return material

    async def buscar_formulas(self, referencia: str) -> list[dict]:
        formulas: list[dict] = []
        pagina = 1
        while True:
            resultado = await self._get("/formulas", {"buscar": referencia, "pagina": pagina})
            registros = resultado.get("formulas")
            total_paginas = resultado.get("totalPaginas")
            pagina_actual = resultado.get("pagina")
            if (
                not isinstance(registros, list)
                or any(not isinstance(formula, dict) for formula in registros)
                or type(total_paginas) is not int
                or total_paginas < 0
                or type(pagina_actual) is not int
                or pagina_actual != pagina
            ):
                raise TypeError("Materiales devolvió un listado de fórmulas inválido")
            formulas.extend(registros)
            if pagina >= total_paginas:
                return formulas
            pagina += 1

    async def obtener_formula(self, formula_id: str) -> dict:
        if settings.external_mode == "mock":
            return {
                "estado": "APROBADA",
                "version": 1,
                "items": [
                    {
                        "codigo": "ACERO",
                        "descripcion": "Acero",
                        "cantidad": 100,
                        "unidad": "g",
                    }
                ],
            }
        return await self._get(f"/formulas/{quote(formula_id, safe='')}")

    async def _get(self, path: str, params: dict[str, str | int] | None = None) -> dict:
        api_key = settings.materiales_api_key.get_secret_value().strip()
        if not api_key:
            raise ValueError("MATERIALES_API_KEY no está configurada")
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.get(
                f"{settings.materiales_base_url.rstrip('/')}{path}",
                params=params,
                headers={"X-API-Key": api_key},
            )
            response.raise_for_status()
            payload = response.json(parse_float=Decimal)
            if not isinstance(payload, dict):
                raise TypeError("Materiales devolvió una respuesta inválida")
            return payload
