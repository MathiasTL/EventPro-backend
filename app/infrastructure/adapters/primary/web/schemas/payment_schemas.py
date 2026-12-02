"""Esquemas de la API de pagos; únicamente en el adaptador HTTP."""

from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.application.dtos.payment_dto import ApprovalBlocker
from app.domain.entities.payment import (
    ManualReviewReason,
    PaymentAuditStatus,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.infrastructure.adapters.primary.web.schemas.payment_method import (
    RefundMethod,
)

ScheduleAmount = Decimal


class PaymentCreateResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_id: UUID
    concept: PaymentConcept
    validation_status: PaymentValidationStatus
    message: str


class PaymentReadResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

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
    has_evidence: bool = Field(
        description="False en pagos de Mercado Pago: no hay imagen y se muestran sus datos."
    )
    mp_payment_id: str | None = Field(
        default=None, description="Id del pago en Mercado Pago.", examples=["1234567890"]
    )
    mp_date_approved: datetime | None = Field(
        default=None, description="Fecha en que Mercado Pago aprobó el pago."
    )
    approvable: bool = Field(
        default=False,
        description=(
            "True si el panel puede ofrecer «Aprobar». False si aprobar siempre fallaría; "
            "el motivo está en approvable_reason."
        ),
    )
    approvable_reason: ApprovalBlocker | None = Field(
        default=None,
        description=(
            "PAYMENT_NOT_PENDING (no es un adelanto pendiente), QUOTE_NOT_CONVERTIBLE (la "
            "cotización ya no admite el evento: corresponde devolver el pago) o "
            "ADVANCE_ALREADY_VERIFIED (la cotización ya tiene otro adelanto verificado)."
        ),
    )
    manual_review_reason: ManualReviewReason | None = Field(
        default=None,
        description="Por qué el adelanto necesita a un encargado (sobrecupo, conflicto, etc.).",
    )


class PaymentPageResponse(BaseModel):
    items: list[PaymentReadResponse]
    page: int
    page_size: int
    total: int


class PaymentVerifyRequest(BaseModel):
    status: Literal["VERIFIED", "REJECTED", "DUPLICATE"] = Field(
        description=(
            "DUPLICATE: la cotización ya tiene otro adelanto verificado; el pago pasa a "
            "REFUND_PENDING (motivo DUPLICATE) para devolverlo con PATCH /payments/{id}/refund."
        )
    )
    rejection_reason: str | None = None
    event_id: UUID | None = Field(
        default=None,
        description=(
            "Opcional. Si se omite en un ADVANCE, el backend crea (o reutiliza) el evento "
            "AWAITING_SIGNATURE de la cotización y la convierte."
        ),
    )


class PaymentVerifyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_id: UUID
    validation_status: PaymentValidationStatus
    rejection_reason: str | None
    event_id: UUID | None = None


class PaymentAuditRequest(BaseModel):
    audit_status: PaymentAuditStatus
    audit_notes: str | None = None


class PaymentAuditResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_id: UUID
    audit_status: PaymentAuditStatus
    audited_at: datetime


class PaymentRefundRequest(BaseModel):
    refund_method: RefundMethod | None = Field(
        default=None,
        description=(
            "Medio por el que se devolvió. Opcional: si no viene, el del pago. Admite "
            "MERCADO_PAGO (un duplicado del link se devuelve por el mismo medio); nunca "
            "UNSPECIFIED."
        ),
    )
    transaction_reference: str | None = None
    notes: str | None = None


class PaymentRefundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    payment_id: UUID
    validation_status: PaymentValidationStatus
    # Medio de la devolución: el indicado o, si no vino, el del pago.
    refund_method: PaymentMethod
