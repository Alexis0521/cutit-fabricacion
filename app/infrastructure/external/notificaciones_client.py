import os
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import SecretStr

from app.application.schemas.notificacion_schema import (
    CondicionUrgenteCreate,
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
    async def consultar_bajo_stock(
        self,
        leida: bool | None = None,
        desde: datetime | None = None,
        hasta: datetime | None = None,
    ) -> list[dict]:
        if settings.external_mode == "mock":
            return []

        params: dict[str, str | int] = {
            "tipo": "STOCK_BAJO_PRODUCTO",
            "pagina": 1,
            "tamano": 100,
        }

        if leida is not None:
            params["leida"] = str(leida).lower()

        if desde is not None:
            params["desde"] = desde.isoformat()

        if hasta is not None:
            params["hasta"] = hasta.isoformat()

        notificaciones: list[dict] = []
        pagina = 1

        async with httpx.AsyncClient(
            timeout=settings.external_timeout_seconds
        ) as client:
            while True:
                params["pagina"] = pagina

                response = await client.get(
                    f"{settings.notificaciones_base_url.rstrip('/')}"
                    "/notificaciones/estado",
                    headers=self._api_key_header(),
                    params=params,
                )

                response.raise_for_status()

                if response.status_code != 200:
                    raise httpx.HTTPStatusError(
                        "Notificaciones devolvió un estado inesperado",
                        request=response.request,
                        response=response,
                    )

                listado = ListadoNotificacionesResponse.model_validate(
                response.json()
                )

                if listado.pagina != pagina:
                    raise ValueError(
                        "Notificaciones devolvió una página inesperada"
                    )

                notificaciones.extend(
                    item.model_dump(mode="json")
                    for item in listado.items
                )

                if pagina >= listado.totalPaginas:
                    break

                pagina += 1

        return notificaciones

    async def obtener_estado(
        self, notificacion_id: UUID
    ) -> ItemNotificacionResponse | None:
        if settings.external_mode == "mock":
            return NOTIFICACION_STOCK_MOCK if notificacion_id == NOTIFICACION_STOCK_MOCK.id else None

        headers = self._api_key_header()
        async with httpx.AsyncClient(timeout=settings.external_timeout_seconds) as client:
            for tipo in ("STOCK_BAJO_PRODUCTO", None):
                params: dict[str, str | int] = {"pagina": 1, "tamano": 100}
                if tipo is not None:
                    params["tipo"] = tipo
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
                        if item.id == notificacion_id and item.destino == "fabricacion":
                            return item
                    if listado.pagina >= listado.totalPaginas:
                        break
                    params["pagina"] = listado.pagina + 1
        return None


    async def marcar_como_leida(
        self, notificacion_id: str
    ) -> dict[str, object] | None:
        if settings.external_mode == "mock":
            return None

        notification_id = UUID(notificacion_id)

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
                raise ValueError(
                    "Notificaciones devolvió un estado inesperado"
                )

            resultado = response.json()

            if not isinstance(resultado, dict):
                raise TypeError(
                    "Notificaciones devolvió una respuesta inválida"
                )

            return resultado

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
