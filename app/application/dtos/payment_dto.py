"""Contratos de aplicación para pagos (E5)."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentAuditStatus,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.entities.quote import QuoteStatus


class ApprovalBlocker(StrEnum):
    """Por qué aprobar el adelanto desde el panel siempre fallaría (``approvable_reason``)."""

    # No es un adelanto pendiente de verificar o de aprobación manual.
    PAYMENT_NOT_PENDING = "PAYMENT_NOT_PENDING"
    # La cotización ya no admite crear el evento (409 quote-not-convertible): hay que devolverlo.
    QUOTE_NOT_CONVERTIBLE = "QUOTE_NOT_CONVERTIBLE"
    # La cotización ya tiene otro adelanto verificado (409 advance-already-verified).
    ADVANCE_ALREADY_VERIFIED = "ADVANCE_ALREADY_VERIFIED"


@dataclass(frozen=True)
class QuoteApprovalFacts:
    """Lo que decide si un adelanto de la cotización se puede aprobar."""

    status: QuoteStatus
    has_event: bool
    verified_advance_id: UUID | None


@dataclass(frozen=True)
class CreateAdvancePaymentInput:
    quote_id: UUID
    payment_method: PaymentMethod
    amount: Decimal
    evidence_path: str
    transaction_reference: str | None = None


@dataclass(frozen=True)
class PaymentCreatedDTO:
    payment_id: UUID
    concept: PaymentConcept
    validation_status: PaymentValidationStatus
    message: str


@dataclass(frozen=True)
class PaymentReadDTO:
    payment_id: UUID
    quote_id: UUID
    concept: PaymentConcept
    payment_method: PaymentMethod
    amount: Decimal
    validation_status: PaymentValidationStatus
    audit_status: PaymentAuditStatus | None
    event_id: UUID | None
    transaction_reference: str | None
    rejection_reason: str | None
    verified_by_user_id: UUID | None
    verified_at: datetime | None
    registered_by_user_id: UUID | None
    audited_by_user_id: UUID | None
    audited_at: datetime | None
    audit_notes: str | None
    created_at: datetime
    has_evidence: bool = True
    mp_payment_id: str | None = None
    mp_date_approved: datetime | None = None
    manual_review_reason: ManualReviewReason | None = None

    # Punto 4 de la revisión del PR #64: el panel solo ofrece «Aprobar» si es True.
    approvable: bool = False
    approvable_reason: ApprovalBlocker | None = None

    @classmethod
    def from_entity(cls, item: Payment, *, blocker: ApprovalBlocker | None) -> "PaymentReadDTO":
        return cls(
            approvable=blocker is None,
            approvable_reason=blocker,
            payment_id=item.id,
            quote_id=item.quote_id,
            concept=item.concept,
            payment_method=item.payment_method,
            amount=item.amount.amount,
            validation_status=item.validation_status,
            audit_status=item.audit_status,
            event_id=item.event_id,
            transaction_reference=item.transaction_reference,
            rejection_reason=item.rejection_reason,
            verified_by_user_id=item.verified_by_user_id,
            verified_at=item.verified_at,
            registered_by_user_id=item.registered_by_user_id,
            audited_by_user_id=item.audited_by_user_id,
            audited_at=item.audited_at,
            audit_notes=item.audit_notes,
            created_at=item.created_at,
            has_evidence=item.evidence_path is not None,
            mp_payment_id=item.mp_payment_id,
            mp_date_approved=item.mp_date_approved,
            manual_review_reason=item.manual_review_reason,
        )


@dataclass(frozen=True)
class PaymentFilters:
    validation_status: PaymentValidationStatus | None = None
    concept: PaymentConcept | None = None
    audit_status: PaymentAuditStatus | None = None
    quote_id: UUID | None = None
    event_id: UUID | None = None
    from_date: datetime | None = None
    to_date: datetime | None = None
    # Pendientes de validar por un encargado (spec 10, 4.5): el indicador persistente del panel.
    attention: bool = False
    page: int = 1
    page_size: int = 20


# Estados que necesitan a un encargado: comprobante por validar, aprobación manual y devolución.
ATTENTION_STATUSES = (
    PaymentValidationStatus.PENDING_VERIFICATION,
    PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL,
    PaymentValidationStatus.REFUND_PENDING,
)


@dataclass(frozen=True)
class PaymentPageDTO:
    items: list[PaymentReadDTO]
    page: int
    page_size: int
    total: int


@dataclass(frozen=True)
class VerifyPaymentInput:
    payment_id: UUID
    action: str  # "VERIFIED" | "REJECTED" | "DUPLICATE"
    verified_by_user_id: UUID
    event_id: UUID | None = None
    rejection_reason: str | None = None


@dataclass(frozen=True)
class VerifyPaymentDTO:
    payment_id: UUID
    validation_status: PaymentValidationStatus
    rejection_reason: str | None
    event_id: UUID | None = None


@dataclass(frozen=True)
class AuditPaymentInput:
    payment_id: UUID
    audited_by_user_id: UUID
    audit_status: PaymentAuditStatus
    audit_notes: str | None = None


@dataclass(frozen=True)
class AuditPaymentDTO:
    payment_id: UUID
    audit_status: PaymentAuditStatus
    audited_at: datetime


@dataclass(frozen=True)
class RefundPaymentDTO:
    payment_id: UUID
    validation_status: PaymentValidationStatus
    refund_method: PaymentMethod
