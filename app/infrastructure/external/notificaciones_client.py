import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.application.schemas.notificacion_schema import (
    AlertaNotificacionResponse,
    CondicionUrgenteCreate,
    DetalleNotificacionResponse,
    FiltrosNotificacionesStock,
    ItemNotificacionResponse,
    ListadoNotificacionesResponse,
)
from app.core.config import settings

NOTIFICACION_STOCK_MOCK = DetalleNotificacionResponse(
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
    alerta=AlertaNotificacionResponse(activa=True),
)
_notificacion_mock = NOTIFICACION_STOCK_MOCK


class NotificacionesClient:
    async def obtener_estado(
        self, notificacion_id: UUID
    ) -> DetalleNotificacionResponse | None:
        if settings.external_mode == "mock":
            return _notificacion_mock if notificacion_id == _notificacion_mock.id else None

        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            return await self._obtener_detalle(client, self._api_key_header(), notificacion_id)

    async def marcar_leida(self, notificacion_id: UUID) -> bool:
        global _notificacion_mock
        if settings.external_mode == "mock":
            detalle = await self.obtener_estado(notificacion_id)
            if detalle is None:
                return False
            if not detalle.leida:
                _notificacion_mock = detalle.model_copy(update={"leida": True, "fechaLectura": datetime.now(UTC)})
            return True

        headers = self._api_key_header()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            detalle = await self._obtener_detalle(client, headers, notificacion_id)
            if detalle is None:
                return False
            if detalle.leida:
                return True
            response = await client.patch(f"{self._url_estado(notificacion_id)}/leida", headers=headers)
            if response.status_code == 404:
                return False
            response.raise_for_status()
            if response.status_code not in (200, 204):
                raise ValueError("Estado HTTP inesperado al marcar la notificación como leída")
            confirmacion = await self._obtener_detalle(client, headers, notificacion_id)
            if confirmacion is None or not confirmacion.leida:
                raise ValueError("Notificaciones no confirmó el estado de lectura")
            return True

    async def _obtener_detalle(
        self, client: httpx.AsyncClient, headers: dict[str, str], notificacion_id: UUID,
    ) -> DetalleNotificacionResponse | None:
        response = await client.get(self._url_estado(notificacion_id), headers=headers)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Estado HTTP inesperado al consultar la notificación")
        detalle = DetalleNotificacionResponse.model_validate(response.json())
        if detalle.id != notificacion_id:
            raise ValueError("Notificaciones devolvió un UUID distinto del solicitado")
        if detalle.leida != (detalle.fechaLectura is not None):
            raise ValueError("Notificaciones devolvió un estado de lectura inconsistente")
        return detalle if detalle.destino == "fabricacion" else None

    @staticmethod
    def _url_estado(notificacion_id: UUID) -> str:
        return f"{settings.notificaciones_base_url.rstrip('/')}/notificaciones/estado/{notificacion_id}"

    async def listar_bajo_stock(
        self, filtros: FiltrosNotificacionesStock,
    ) -> list[ItemNotificacionResponse]:
        if settings.external_mode == "mock":
            item = _notificacion_mock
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
