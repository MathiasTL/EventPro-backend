"""Contratos puros para cobrar el saldo pre-show e iniciar el evento."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from uuid import UUID

from app.domain.entities.payment import (
    PaymentAuditStatus,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.value_objects.event_status import EventStatus


@dataclass(frozen=True)
class CollectEventBalanceInput:
    event_id: UUID
    amount: Decimal
    payment_method: PaymentMethod
    evidence_data: bytes
    evidence_content_type: str
    evidence_filename: str
    transaction_reference: str | None = None


@dataclass(frozen=True)
class BalancePaymentDTO:
    payment_id: UUID
    concept: PaymentConcept
    amount: Decimal
    validation_status: PaymentValidationStatus
    audit_status: PaymentAuditStatus


@dataclass(frozen=True)
class BalanceCollectionDTO:
    event_id: UUID
    status: EventStatus
    show_started_at: datetime
    payment: BalancePaymentDTO
