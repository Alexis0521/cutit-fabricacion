import os
from typing import Literal
from urllib.parse import quote, urlsplit

import httpx
from pydantic import SecretStr

from app.application.schemas.notificacion_schema import CondicionUrgenteCreate
from app.core.config import settings


class NotificacionesClient:
    async def obtener_estado(self, notificacion_id: str) -> dict[str, object] | None:
        if settings.external_mode == "mock":
            return None

        notification_id = quote(notificacion_id, safe="")
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.get(
                f"{settings.notificaciones_base_url.rstrip('/')}/notificaciones/estado/{notification_id}",
                headers=self._api_key_header(),
            )
            response.raise_for_status()
            if response.status_code != 200:
                raise httpx.HTTPStatusError(
                    "Notificaciones devolvió un estado inesperado",
                    request=response.request,
                    response=response,
                )
            result = response.json()
            if not isinstance(result, dict):
                raise TypeError("Notificaciones devolvió una respuesta inválida")
            return result

    async def marcar_como_leida(
        self, notificacion_id: str
    ) -> dict[str, object] | None:
        if settings.external_mode == "mock":
            return None

        notification_id = quote(notificacion_id, safe="")

        async with httpx.AsyncClient(
            timeout=settings.external_timeout_seconds
        ) as client:
            response = await client.patch(
                f"{settings.notificaciones_base_url.rstrip('/')}"
                f"/notificaciones/estado/{notification_id}/leida",
                headers=self._api_key_header(),
            )

            response.raise_for_status()

            if response.status_code != 200:
                raise httpx.HTTPStatusError(
                    "Notificaciones devolvió un estado inesperado",
                    request=response.request,
                    response=response,
                )

            result = response.json()

            if not isinstance(result, dict):
                raise TypeError(
                    "Notificaciones devolvió una respuesta inválida"
                )

            return result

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
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            response = await client.put(
                f"{settings.notificaciones_base_url.rstrip('/')}/notificaciones/callbacks",
                headers=self._api_key_header(),
                json={"url": callback_url},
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

            secret = result.get("secreto")
            if secret is not None:
                if not isinstance(secret, str) or len(secret) < 32:
                    raise ValueError("Notificaciones devolvió un secreto de callback inválido")
                settings.notificaciones_callback_secret = SecretStr(secret)
                os.environ["NOTIFICACIONES_CALLBACK_SECRET"] = secret
            elif not settings.notificaciones_callback_secret.get_secret_value():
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
