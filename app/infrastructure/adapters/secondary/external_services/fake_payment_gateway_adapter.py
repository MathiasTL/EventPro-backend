"""Pasarela de pagos en memoria para pruebas: simula Mercado Pago sin red.

Guarda las preferencias creadas y permite registrar pagos con ``add_payment``. Con ``fail_with``
cada operación lanza el error indicado, para probar la resiliencia ante caídas o rechazos.
"""

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from itertools import count
from uuid import UUID

from app.application.dtos.payment_gateway_dto import (
    APPROVED_STATUS,
    CreatedPaymentPreference,
    GatewayPayment,
    PaymentPreferenceRequest,
)
from app.domain.exceptions.payment_gateway_exceptions import PaymentGatewayRejectedError

FAKE_CHECKOUT_BASE_URL = "https://fake-mercadopago.invalid/checkout"


@dataclass(frozen=True)
class FakePreference:
    preference_id: str
    request: PaymentPreferenceRequest
    expires_at: datetime


class FakePaymentGatewayAdapter:
    def __init__(self) -> None:
        self.preferences: dict[str, FakePreference] = {}
        self.payments: dict[str, GatewayPayment] = {}
        self.calls: list[str] = []
        self.fail_with: Exception | None = None
        self._by_quote: dict[UUID, str] = {}
        self._ids = count(1)

    async def create_preference(
        self, request: PaymentPreferenceRequest
    ) -> CreatedPaymentPreference:
        self._record("create_preference")
        preference_id = self._by_quote.get(request.quote_id)
        if preference_id is None:  # Misma clave de idempotencia: la misma preferencia.
            preference_id = f"fake-pref-{next(self._ids)}"
            self._by_quote[request.quote_id] = preference_id
            self.preferences[preference_id] = FakePreference(
                preference_id, request, request.expires_at
            )
        return CreatedPaymentPreference(
            preference_id=preference_id,
            checkout_url=f"{FAKE_CHECKOUT_BASE_URL}?pref_id={preference_id}",
        )

    async def get_payment(self, mp_payment_id: str) -> GatewayPayment | None:
        self._record("get_payment")
        return self.payments.get(mp_payment_id)

    async def search_payments(self, external_reference: str) -> Sequence[GatewayPayment]:
        self._record("search_payments")
        matches = [p for p in self.payments.values() if p.external_reference == external_reference]
        return list(reversed(matches))

    async def expire_preference(self, preference_id: str, *, at: datetime) -> None:
        self._record("expire_preference")
        preference = self.preferences.get(preference_id)
        if preference is None:
            raise PaymentGatewayRejectedError("Mercado Pago no encontró la preferencia a vencer")
        self.preferences[preference_id] = replace(preference, expires_at=at)

    def add_payment(
        self,
        *,
        quote_id: UUID,
        amount: Decimal,
        date_approved: datetime | None,
        status: str = APPROVED_STATUS,
        currency: str = "PEN",
        mp_payment_id: str | None = None,
    ) -> GatewayPayment:
        payment = GatewayPayment(
            mp_payment_id=mp_payment_id or str(9_000_000 + next(self._ids)),
            status=status,
            status_detail="accredited" if status == APPROVED_STATUS else None,
            amount=amount,
            currency=currency,
            external_reference=str(quote_id),
            date_approved=date_approved,
        )
        self.payments[payment.mp_payment_id] = payment
        return payment

    def _record(self, operation: str) -> None:
        self.calls.append(operation)
        if self.fail_with is not None:
            raise self.fail_with
