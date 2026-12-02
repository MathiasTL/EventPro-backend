"""Pasarela de pagos del adelanto (Mercado Pago Checkout Pro, spec 10).

Todas las operaciones lanzan ``PaymentGatewayUnavailableError`` ante fallas transitorias y
``PaymentGatewayRejectedError`` cuando la pasarela rechaza la petición.
"""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol

from app.application.dtos.payment_gateway_dto import (
    CreatedPaymentPreference,
    GatewayPayment,
    PaymentPreferenceRequest,
)


class IPaymentGatewayPort(Protocol):
    async def create_preference(
        self, request: PaymentPreferenceRequest
    ) -> CreatedPaymentPreference:
        """Crea la preferencia; repetirla para la misma cotización no duplica el cobro."""

    async def get_payment(self, mp_payment_id: str) -> GatewayPayment | None:
        """El pago con ese id, o ``None`` si la pasarela no lo conoce."""

    async def search_payments(self, external_reference: str) -> Sequence[GatewayPayment]:
        """Pagos con esa referencia externa (el id de la cotización), los más recientes primero."""

    async def expire_preference(self, preference_id: str, *, at: datetime) -> None:
        """Adelanta el vencimiento de la preferencia a ``at`` para que no acepte más pagos."""
