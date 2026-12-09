import re
from datetime import date
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import httpx

from app.core.config import settings

MATERIA_PRIMA = "MATERIA_PRIMA"
TERCERO = "ARTICULO_TERCEROS"
PRODUCTO_TERMINADO = "PRODUCTO_TERMINADO"
UNIDADES_MATERIA_PRIMA = frozenset({"und", "g", "kg", "mL", "L", "m"})


class InventarioClient:
    async def consultar_disponibilidad(self, codigo: str) -> dict:
        if settings.external_mode == "mock":
            return {"disponible": 10000}

        respuesta = await self._solicitar("GET", f"/articulos/{quote(codigo, safe='')}")
        respuesta.raise_for_status()
        articulo = respuesta.json(parse_float=Decimal)
        if not isinstance(articulo, dict) or articulo.get("codigo") != codigo:
            raise ValueError("Ficha de Inventario inválida")
        tipo = articulo.get("tipo")
        unidad = articulo.get("unidadMedida")
        if tipo not in (MATERIA_PRIMA, TERCERO, PRODUCTO_TERMINADO) or (
            tipo == MATERIA_PRIMA and (
                not isinstance(unidad, str) or unidad not in UNIDADES_MATERIA_PRIMA
            )
        ) or (tipo != MATERIA_PRIMA and unidad is not None):
            raise ValueError("Tipo o unidad de Inventario inválidos")
        try:
            existencias = Decimal(str(articulo.get("existencias")))
        except InvalidOperation as exc:
            raise ValueError("Existencias inválidas") from exc
        if not existencias.is_finite() or existencias < 0:
            raise ValueError("Existencias inválidas")
        ficha = {"disponible": existencias, "tipo": tipo, "unidadMedida": unidad}
        if "umbralMinimo" in articulo:
            ficha["umbralMinimo"] = articulo["umbralMinimo"]
        return ficha

    async def consultar_reposicion(self, codigo: str) -> dict:
        if settings.external_mode == "mock" and codigo == "PT-00001":
            return {"disponible": Decimal(2), "umbralMinimo": Decimal(10), "tipo": PRODUCTO_TERMINADO}
        return await self.consultar_disponibilidad(codigo)

    async def ingresar(self, referencia: str, fecha: date, codigo: str, cantidad: int) -> bool:
        if settings.external_mode == "mock":
            return True
        respuesta = await self._solicitar("POST", "/ingresos/fabricacion", {
            **self._cabecera(referencia, fecha), "codigo": codigo, "cantidad": str(cantidad),
        })
        if respuesta.status_code == 201:
            return True
        if respuesta.status_code in (400, 401, 403, 404, 422):
            return False
        respuesta.raise_for_status()
        raise ValueError("Inventario no confirmó el ingreso")

    async def descontar(
        self, referencia: str, fecha: date, lineas: list[dict[str, str]],
    ) -> tuple[list[dict[str, str]], list[str]]:
        if settings.external_mode == "mock":
            return [], []
        if not 1 <= len(lineas) <= 50:
            raise ValueError("La salida debe tener entre 1 y 50 líneas")
        respuesta = await self._solicitar("POST", "/salidas/fabricacion", {
            **self._cabecera(referencia, fecha), "lineas": lineas,
        })
        if respuesta.status_code in (400, 401, 403, 422):
            try:
                error = respuesta.json()
            except ValueError:
                return lineas, []
            detalles = error.get("lineasRechazadas") if isinstance(error, dict) else None
            return lineas, (
                detalles if isinstance(detalles, list) and all(
                    isinstance(mensaje, str) for mensaje in detalles
                ) else []
            )
        if respuesta.status_code != 201:
            respuesta.raise_for_status()
            raise ValueError("Inventario no confirmó la salida")
        resultado = respuesta.json()
        rechazadas = resultado.get("lineasRechazadas") if isinstance(resultado, dict) else None
        if not isinstance(rechazadas, list):
            raise TypeError("Inventario no identificó las líneas rechazadas")

        indices = set()
        for mensaje in rechazadas:
            coincidencia = (
                re.match(r"^Línea ([1-9][0-9]*):", mensaje)
                if isinstance(mensaje, str) else None
            )
            if coincidencia is None:
                raise ValueError("No se pudo identificar una línea rechazada")
            indice = int(coincidencia[1]) - 1
            if indice >= len(lineas) or indice in indices:
                raise ValueError("Inventario devolvió una línea rechazada inválida")
            indices.add(indice)
        if len(indices) == len(lineas):
            raise ValueError("Inventario devolvió un resultado contradictorio")
        return [lineas[i] for i in sorted(indices)], rechazadas

    @staticmethod
    def _cabecera(referencia: str, fecha: date) -> dict[str, str]:
        if not 1 <= len(referencia) <= 30:
            raise ValueError("Referencia de fabricación inválida")
        return {"referenciaFabricacion": referencia, "fecha": fecha.strftime("%d/%m/%Y")}

    async def _solicitar(
        self, metodo: str, ruta: str, datos: dict | None = None,
    ) -> httpx.Response:
        clave = settings.inventario_api_key.get_secret_value()
        if not clave.strip():
            raise ValueError("INVENTARIO_API_KEY no está configurada")
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            return await client.request(
                metodo, f"{settings.inventario_base_url.rstrip('/')}/inventario{ruta}",
                headers={"X-API-Key": clave}, json=datos,
            )
