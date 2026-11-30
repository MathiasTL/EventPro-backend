"""Cliente HTTP de la API de Mercado Pago.

Es el único lugar donde se adjunta el token de acceso y se clasifican los errores. Los mensajes
de excepción y los logs llevan solo la operación, el código de estado y el tipo de error: nunca
el token, los cuerpos de petición o respuesta, ni URLs con parámetros de consulta.
"""

import asyncio
from collections.abc import Mapping, Sequence
from typing import Any

import httpx

from app.core.logging import get_logger
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)

DEFAULT_BASE_URL = "https://api.mercadopago.com"
IDEMPOTENCY_HEADER = "X-Idempotency-Key"
_AUTH_REJECTED_STATUSES = frozenset({401, 403})
# 408 y 429 (limitación de tasa) son transitorios aunque sean 4xx.
_TRANSIENT_CLIENT_STATUSES = frozenset({408, 429})


class MercadoPagoNotFoundError(Exception):
    """El recurso no existe (404); el adaptador decide qué significa en cada operación."""


def build_mercado_pago_http_client(
    *,
    base_url: str = DEFAULT_BASE_URL,
    timeout_seconds: float,
    connect_timeout_seconds: float,
    transport: httpx.AsyncBaseTransport | None = None,
) -> httpx.AsyncClient:
    """Cliente compartido: timeouts finitos y sin redirecciones (el token no sale del dominio)."""

    return httpx.AsyncClient(
        base_url=base_url.rstrip("/"),
        timeout=httpx.Timeout(timeout_seconds, connect=connect_timeout_seconds),
        follow_redirects=False,
        transport=transport,
    )


class MercadoPagoClient:
    """Envía peticiones a Mercado Pago y traduce los fallos a errores de dominio."""

    def __init__(
        self,
        http: httpx.AsyncClient,
        *,
        access_token: str,
        total_timeout_seconds: float | None = None,
    ) -> None:
        if not access_token.strip():
            raise ValueError("Mercado Pago requiere un token de acceso")
        if total_timeout_seconds is not None and total_timeout_seconds <= 0:
            raise ValueError("total_timeout_seconds debe ser mayor que cero")
        self._http = http
        self._access_token = access_token
        # httpx acota cada fase (conectar, escribir, leer) por separado; este tope acota la
        # llamada completa para que el presupuesto de un turno del bot sea predecible.
        self._total_timeout = total_timeout_seconds

    async def request(
        self,
        method: str,
        path: str,
        *,
        operation: str,
        params: Mapping[str, str | int] | None = None,
        json: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        required_keys: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Devuelve el objeto JSON de la respuesta; un 404 lanza ``MercadoPagoNotFoundError``."""

        log = get_logger("mercado_pago")
        headers = {"Authorization": f"Bearer {self._access_token}"}
        if idempotency_key is not None:
            headers[IDEMPOTENCY_HEADER] = idempotency_key
        try:
            async with asyncio.timeout(self._total_timeout):
                response = await self._http.request(
                    method, path, headers=headers, params=params, json=json
                )
        except (httpx.TimeoutException, TimeoutError) as exc:
            log.warning(
                "mercado_pago_request_failed", operation=operation, error_type=type(exc).__name__
            )
            raise PaymentGatewayUnavailableError(
                f"Mercado Pago no respondió a tiempo en {operation}"
            ) from None
        except httpx.HTTPError as exc:
            log.warning(
                "mercado_pago_request_failed", operation=operation, error_type=type(exc).__name__
            )
            raise PaymentGatewayUnavailableError(
                f"No se pudo conectar con Mercado Pago en {operation}"
            ) from None

        status = response.status_code
        if status == 404:
            raise MercadoPagoNotFoundError(operation)
        if status >= 500 or status in _TRANSIENT_CLIENT_STATUSES:
            log.warning("mercado_pago_request_failed", operation=operation, status=status)
            raise PaymentGatewayUnavailableError(f"Mercado Pago respondió {status} en {operation}")
        if status >= 400:
            if status in _AUTH_REJECTED_STATUSES:
                log.error("mercado_pago_auth_rejected", operation=operation, status=status)
            else:
                log.warning("mercado_pago_request_rejected", operation=operation, status=status)
            raise PaymentGatewayRejectedError(f"Mercado Pago rechazó {operation} ({status})")
        return self._parse_json(response, operation=operation, required_keys=required_keys)

    @staticmethod
    def _parse_json(
        response: httpx.Response, *, operation: str, required_keys: Sequence[str]
    ) -> dict[str, Any]:
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict) or any(key not in body for key in required_keys):
            get_logger("mercado_pago").error(
                "mercado_pago_unexpected_response", operation=operation
            )
            raise PaymentGatewayUnavailableError(
                f"Respuesta inesperada de Mercado Pago en {operation}"
            )
        return body
