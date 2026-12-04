import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.application.schemas.notificacion_schema import (
    CondicionUrgenteCreate,
    FiltrosNotificacionesStock,
    ItemNotificacionResponse,
    ListadoNotificacionesResponse,
)
from app.core.config import settings

NOTIFICACION_STOCK_MOCK = ItemNotificacionResponse(
    id=UUID("123e4567-e89b-42d3-a456-426614174000"),
    tipo="STOCK_BAJO_PRODUCTO",
    destino="fabricacion",
    mensaje="Stock bajo de Cadena diamantada",
    fechaRegistro=datetime(2026, 12, 1, 15, 30, tzinfo=UTC),
    estado="publicada",
    leida=False,
    productoId="PT-00001",
    nombre="Cadena diamantada",
    stockActual=2,
    stockMinimo=10,
)


class NotificacionesClient:
    async def obtener_estado(
        self, notificacion_id: UUID
    ) -> ItemNotificacionResponse | None:
        if settings.external_mode == "mock":
            return NOTIFICACION_STOCK_MOCK if notificacion_id == NOTIFICACION_STOCK_MOCK.id else None

        headers = self._api_key_header()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            for filtros in ({"tipo": "STOCK_BAJO_PRODUCTO"}, {}):
                async for item in self._iterar_estado(client, headers, filtros):
                    if item.id == notificacion_id and item.destino == "fabricacion":
                        return item
        return None

    async def listar_bajo_stock(
        self, filtros: FiltrosNotificacionesStock,
    ) -> list[ItemNotificacionResponse]:
        if settings.external_mode == "mock":
            item = NOTIFICACION_STOCK_MOCK
            if (
                (filtros.leida is not None and item.leida != (filtros.leida == "true"))
                or (filtros.desde is not None and item.fechaRegistro < filtros.desde)
                or (filtros.hasta is not None and item.fechaRegistro > filtros.hasta)
            ):
                return []
            return [item]

        params = {"tipo": "STOCK_BAJO_PRODUCTO"}
        if filtros.leida is not None:
            params["leida"] = filtros.leida
        if filtros.desde is not None:
            params["desde"] = filtros.desde.isoformat()
        if filtros.hasta is not None:
            params["hasta"] = filtros.hasta.isoformat()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            return [
                item async for item in self._iterar_estado(client, self._api_key_header(), params)
                if item.tipo == "STOCK_BAJO_PRODUCTO" and item.destino == "fabricacion"
            ]

    async def _iterar_estado(
        self, client: httpx.AsyncClient, headers: dict[str, str], filtros: dict[str, str],
    ) -> AsyncIterator[ItemNotificacionResponse]:
        params: dict[str, str | int] = {**filtros, "pagina": 1, "tamano": 100}
        while True:
            response = await client.get(
                f"{settings.notificaciones_base_url.rstrip('/')}/notificaciones/estado",
                params=params,
                headers=headers,
            )
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError("Notificaciones devolvió un estado inesperado")
            listado = ListadoNotificacionesResponse.model_validate(response.json())
            if listado.pagina != params["pagina"]:
                raise ValueError("Notificaciones devolvió una página inesperada")
            for item in listado.items:
                yield item
            if listado.pagina >= listado.totalPaginas:
                break
            params["pagina"] = listado.pagina + 1

    async def marcar_leida(self, notificacion_id: UUID) -> bool:
        """PATCH /notificaciones/estado/{id}/leida. Devuelve False si Notificaciones no la encuentra."""
        if settings.external_mode == "mock":
            return notificacion_id == NOTIFICACION_STOCK_MOCK.id

        headers = self._api_key_header()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.patch(
                f"{settings.notificaciones_base_url.rstrip('/')}"
                f"/notificaciones/estado/{notificacion_id}/leida",
                headers=headers,
            )
        if response.status_code == 404 and self._es_error_de_negocio(response):
            # Notificaciones responde {"mensaje": ...} cuando la notificación no existe.
            # Un 404 sin ese formato significa que la ruta aún no está publicada.
            return False
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Notificaciones devolvió un estado inesperado")
        return True

    async def notificar(
        self,
        codigo_condicion: str,
        descripcion: str,
        evento: Literal["DETECTADA", "REPUESTO", "RESUELTA"] = "DETECTADA",
    ) -> dict[str, object] | None:
        if settings.external_mode == "mock":
            return None

        payload = CondicionUrgenteCreate(
            evento=evento,
            codigoCondicion=codigo_condicion,
            descripcion=descripcion,
        ).model_dump()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.post(
                f"{settings.notificaciones_base_url.rstrip('/')}/notificaciones",
                headers=self._api_key_header(),
                json=payload,
            )
            response.raise_for_status()
            if response.status_code not in (200, 201):
                raise httpx.HTTPStatusError(
                    "Notificaciones devolvió un estado inesperado",
                    request=response.request,
                    response=response,
                )
            result = response.json()
            if not isinstance(result, dict):
                raise TypeError("Notificaciones devolvió una respuesta inválida")
            return result

    async def registrar_callback(self, url: str | None = None) -> dict[str, object] | None:
        if settings.external_mode == "mock":
            return None

        callback_url = url or settings.fabricacion_callback_url
        self._validate_callback_url(callback_url)
        url_registro = f"{settings.notificaciones_base_url.rstrip('/')}/notificaciones/callbacks"
        headers = self._api_key_header()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            if not settings.notificaciones_callback_secret.get_secret_value():
                actual = await client.get(url_registro, headers=headers)
                if actual.status_code != 404:
                    actual.raise_for_status()
                    raise RuntimeError(
                        "Configure NOTIFICACIONES_CALLBACK_SECRET antes de actualizar el callback"
                    )

            response = await client.put(url_registro, headers=headers, json={"url": callback_url})
            response.raise_for_status()
            if response.status_code not in (200, 201):
                raise httpx.HTTPStatusError(
                    "Notificaciones devolvió un estado inesperado",
                    request=response.request,
                    response=response,
                )
            result = response.json()
            if not isinstance(result, dict):
                raise TypeError("Notificaciones devolvió una respuesta inválida")

            secret = result.get("secreto")
            if secret is not None:
                if not isinstance(secret, str) or len(secret) < 32:
                    raise ValueError("Notificaciones devolvió un secreto de callback inválido")
                settings.notificaciones_callback_secret = SecretStr(secret)
                os.environ["NOTIFICACIONES_CALLBACK_SECRET"] = secret
            elif response.status_code == 201 or not settings.notificaciones_callback_secret.get_secret_value():
                raise RuntimeError(
                    "Configure NOTIFICACIONES_CALLBACK_SECRET antes de actualizar el callback"
                )
            return {key: value for key, value in result.items() if key != "secreto"}

    @staticmethod
    def _api_key_header() -> dict[str, str]:
        api_key = settings.notificaciones_api_key.get_secret_value()
        if not api_key:
            raise RuntimeError("Configure NOTIFICACIONES_API_KEY para usar Notificaciones")
        return {"X-API-Key": api_key}

    @staticmethod
    def _es_error_de_negocio(response: httpx.Response) -> bool:
        try:
            cuerpo = response.json()
        except ValueError:
            return False
        return isinstance(cuerpo, dict) and isinstance(cuerpo.get("mensaje"), str)

    @staticmethod
    def validar_url_callback(url: str) -> None:
        NotificacionesClient._validate_callback_url(url)

    @staticmethod
    def _validate_callback_url(url: str) -> None:
        parsed = urlsplit(url)
        if (
            len(url) > 2048
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("La URL del callback debe ser una dirección HTTPS válida")
