"""Datos que intercambia la aplicación con la pasarela de pagos (spec 10, 4.1 y 4.9)."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.domain.value_objects.money import Money

# Estado de Mercado Pago de un pago acreditado; los demás no confirman el adelanto.
APPROVED_STATUS = "approved"


@dataclass(frozen=True)
class PaymentPreferenceRequest:
    """Preferencia de Checkout Pro por el adelanto exacto de una cotización."""

    quote_id: UUID
    amount: Money
    description: str
    expires_at: datetime


@dataclass(frozen=True)
class CreatedPaymentPreference:
    preference_id: str
    checkout_url: str


@dataclass(frozen=True)
class GatewayPayment:
    """Pago tal como lo informa ``GET /v1/payments/{id}``; la aplicación decide si lo acepta."""

    mp_payment_id: str
    status: str
    status_detail: str | None
    amount: Decimal
    currency: str
    external_reference: str | None
    date_approved: datetime | None

    @property
    def is_approved(self) -> bool:
        return self.status == APPROVED_STATUS
