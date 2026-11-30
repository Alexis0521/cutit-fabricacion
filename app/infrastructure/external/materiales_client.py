from urllib.parse import quote

import httpx

from app.core.config import settings


class MaterialesClient:
    async def obtener_material(self, referencia: str) -> dict:
        if settings.external_mode == "mock":
            return {"id": referencia, "estado": "ACTIVO"}
        referencia_codificada = quote(referencia, safe="")
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.get(f"{settings.materiales_base_url}/materiales/{referencia_codificada}")
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError("Materiales devolvió una respuesta inválida")
            return payload

    async def obtener_formula(self, formula_id: str) -> dict:
        if settings.external_mode == "mock":
            return {
                "estado": "APROBADA",
                "version": "1.0",
                "items": [
                    {
                        "codigo": "ACERO",
                        "descripcion": "Acero",
                        "cantidad": 100,
                        "unidad": "g",
                    }
                ],
            }
        formula_codificada = quote(formula_id, safe="")
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.get(
                f"{settings.materiales_base_url}/formulas/{formula_codificada}"
            )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise TypeError("Materiales devolvió una fórmula inválida")
            return payload
