"""Resultado de procesar un pago de Mercado Pago (spec 10, 4.9)."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.domain.entities.payment import ManualReviewReason, PaymentValidationStatus


class ProcessStatus(StrEnum):
    VERIFIED = "VERIFIED"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    DUPLICATE = "DUPLICATE"
    ALREADY_PROCESSED = "ALREADY_PROCESSED"
    NOT_APPROVED = "NOT_APPROVED"
    NOT_FOUND = "NOT_FOUND"
    UNKNOWN_REFERENCE = "UNKNOWN_REFERENCE"
    GATEWAY_DISABLED = "GATEWAY_DISABLED"
    GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"


@dataclass(frozen=True)
class ProcessOutcome:
    """Qué pasó con el pago, para que cada entrada sepa qué responder."""

    status: ProcessStatus
    mp_payment_id: str
    quote_id: UUID | None = None
    payment_id: UUID | None = None
    payment_status: PaymentValidationStatus | None = None
    event_id: UUID | None = None
    review_reason: ManualReviewReason | None = None
    contract_issued: bool = False
    voided_quote_ids: tuple[UUID, ...] = ()

    @property
    def retryable(self) -> bool:
        """Mercado Pago no respondió: el webhook debe pedir reintento (5xx)."""

        return self.status is ProcessStatus.GATEWAY_UNAVAILABLE
