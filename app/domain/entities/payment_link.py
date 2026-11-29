"""Link de pago del adelanto con Mercado Pago Checkout Pro (spec 10, D1, D3 y D5).

Una cotización tiene como máximo un link: la preferencia de Mercado Pago por el monto del
adelanto. El link vence a la vez que la cotización o 24 horas antes del inicio del evento, lo
que ocurra primero; si la vigencia resultante es menor que el mínimo no se crea (sección 9.1).
"""

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.domain.exceptions.resource_exceptions import ValidationError

LIMA = ZoneInfo("America/Lima")
# D3: el link deja de cobrar 24 horas antes del inicio del evento.
EVENT_LEAD_TIME = timedelta(hours=24)
# Sección 9.1: con menos de una hora de vigencia no se crea el link.
MIN_LINK_VALIDITY = timedelta(hours=1)


class PaymentLinkStatus(StrEnum):
    ACTIVE = "ACTIVE"
    # Anulado porque otro pago confirmó el horario y esta cotización quedó en conflicto (D5).
    VOIDED = "VOIDED"


def _require_aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValidationError(f"{name} debe incluir zona horaria")
    return value.astimezone(UTC)


def payment_link_expiry(
    *,
    quote_expires_at: datetime,
    event_date: date,
    event_time: time,
    now: datetime,
    min_validity: timedelta = MIN_LINK_VALIDITY,
) -> datetime | None:
    """Vencimiento del link según D3, en UTC; ``None`` si quedaría menos de ``min_validity``.

    La hora del evento es hora de Lima: el inicio se construye en America/Lima antes de restar
    las 24 horas.
    """

    if min_validity <= timedelta(0):
        raise ValidationError("min_validity debe ser positivo")
    quote_deadline = _require_aware(quote_expires_at, "quote_expires_at")
    instant = _require_aware(now, "now")
    event_start = datetime.combine(event_date, event_time, tzinfo=LIMA).astimezone(UTC)
    expires_at = min(quote_deadline, event_start - EVENT_LEAD_TIME)
    if expires_at - instant < min_validity:
        return None
    return expires_at


@dataclass(kw_only=True)
class PaymentLink:
    quote_id: UUID
    preference_id: str
    checkout_url: str
    expires_at: datetime
    status: PaymentLinkStatus = PaymentLinkStatus.ACTIVE
    voided_at: datetime | None = None
    id: UUID = field(default_factory=uuid4)
    created_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        if not isinstance(self.quote_id, UUID):
            raise ValidationError("quote_id debe ser UUID")
        if not self.preference_id or not self.preference_id.strip():
            raise ValidationError("preference_id no puede estar vacío")
        if not self.checkout_url.startswith("https://"):
            raise ValidationError("checkout_url debe ser una URL HTTPS")
        self.expires_at = _require_aware(self.expires_at, "expires_at")
        self.created_at = _require_aware(self.created_at, "created_at")
        if self.voided_at is not None:
            self.voided_at = _require_aware(self.voided_at, "voided_at")
        if (self.status is PaymentLinkStatus.VOIDED) != (self.voided_at is not None):
            raise ValidationError("voided_at se informa solo en un link anulado")

    def is_active_at(self, now: datetime) -> bool:
        """El link cobra: no se anuló y no venció."""

        instant = _require_aware(now, "now")
        return self.status is PaymentLinkStatus.ACTIVE and instant < self.expires_at

    def accepts_approval_at(self, date_approved: datetime) -> bool:
        """Sección 4.8: un pago vale si Mercado Pago lo aprobó hasta el vencimiento del link.

        Un link anulado no cambia la respuesta: el pago aprobado antes de anularlo se acepta y
        lo resuelve la revalidación de cupo (4.4).
        """

        return _require_aware(date_approved, "date_approved") <= self.expires_at

    def void(self, now: datetime) -> None:
        """D5: otra cotización confirmó el horario; idempotente."""

        if self.status is PaymentLinkStatus.VOIDED:
            return
        self.status = PaymentLinkStatus.VOIDED
        self.voided_at = _require_aware(now, "now")
