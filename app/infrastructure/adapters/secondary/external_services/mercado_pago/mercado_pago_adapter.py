"""Adaptador real de ``IPaymentGatewayPort`` sobre la API de Mercado Pago (Checkout Pro)."""

from collections.abc import Callable, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import quote

from app.application.dtos.payment_gateway_dto import (
    CreatedPaymentPreference,
    GatewayPayment,
    PaymentPreferenceRequest,
)
from app.core.logging import get_logger
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_client import (  # noqa: E501
    MercadoPagoClient,
    MercadoPagoNotFoundError,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_payloads import (  # noqa: E501
    InvalidGatewayPayloadError,
    build_expire_preference_payload,
    build_preference_payload,
    idempotency_key_for_preference,
    parse_payment,
    parse_payment_search,
    parse_preference,
)

# Una cotización tiene un solo link; más resultados que estos indicarían otro problema.
SEARCH_LIMIT = 30


class MercadoPagoPaymentGatewayAdapter:
    def __init__(
        self,
        client: MercadoPagoClient,
        *,
        notification_url: str | None = None,
        back_url: str | None = None,
    ) -> None:
        self._client = client
        self._notification_url = notification_url or None
        self._back_url = back_url or None

    async def create_preference(
        self, request: PaymentPreferenceRequest
    ) -> CreatedPaymentPreference:
        operation = "create_preference"
        payload = build_preference_payload(
            request, notification_url=self._notification_url, back_url=self._back_url
        )
        try:
            body = await self._client.request(
                "POST",
                "/checkout/preferences",
                operation=operation,
                json=payload,
                idempotency_key=idempotency_key_for_preference(request),
            )
        except MercadoPagoNotFoundError:
            raise self._unexpected(operation, "not_found") from None
        return self._parse(operation, parse_preference, body)

    async def get_payment(self, mp_payment_id: str) -> GatewayPayment | None:
        operation = "get_payment"
        if not mp_payment_id.strip().isdigit():
            # Los ids de pago son numéricos; otro valor viene de una notificación manipulada.
            raise PaymentGatewayRejectedError("Id de pago de Mercado Pago inválido")
        try:
            body = await self._client.request(
                "GET", f"/v1/payments/{mp_payment_id.strip()}", operation=operation
            )
        except MercadoPagoNotFoundError:
            return None
        return self._parse(operation, parse_payment, body)

    async def search_payments(self, external_reference: str) -> Sequence[GatewayPayment]:
        operation = "search_payments"
        try:
            body = await self._client.request(
                "GET",
                "/v1/payments/search",
                operation=operation,
                params={
                    "external_reference": external_reference,
                    "sort": "date_created",
                    "criteria": "desc",
                    "limit": SEARCH_LIMIT,
                },
            )
        except MercadoPagoNotFoundError:
            return []
        return self._parse(operation, parse_payment_search, body)

    async def expire_preference(self, preference_id: str, *, at: datetime) -> None:
        operation = "expire_preference"
        try:
            await self._client.request(
                "PUT",
                f"/checkout/preferences/{quote(preference_id, safe='')}",
                operation=operation,
                json=build_expire_preference_payload(at),
            )
        except MercadoPagoNotFoundError:
            raise PaymentGatewayRejectedError(
                "Mercado Pago no encontró la preferencia a vencer"
            ) from None

    def _parse[T](
        self, operation: str, parser: Callable[[dict[str, Any]], T], body: dict[str, Any]
    ) -> T:
        try:
            return parser(body)
        except InvalidGatewayPayloadError as exc:
            raise self._unexpected(operation, str(exc)) from None

    @staticmethod
    def _unexpected(operation: str, field: str) -> PaymentGatewayUnavailableError:
        get_logger("mercado_pago").error(
            "mercado_pago_unexpected_response", operation=operation, field=field
        )
        return PaymentGatewayUnavailableError(
            f"Respuesta inesperada de Mercado Pago en {operation}"
        )
