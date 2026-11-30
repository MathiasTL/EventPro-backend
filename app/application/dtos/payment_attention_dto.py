"""Aviso al encargado de que un pago necesita su atención (spec 10, 4.5)."""

from dataclasses import dataclass
from enum import StrEnum
from uuid import UUID

from app.domain.entities.payment import ManualReviewReason


class PaymentAttentionReason(StrEnum):
    """Los siete casos de 4.5; la discrepancia se separa en monto o referencia y fecha tardía."""

    # El cliente envió una captura (Yape, Plin o transferencia).
    RECEIPT_RECEIVED = "RECEIPT_RECEIVED"
    # El cliente dijo que pagó y no hay pago en Mercado Pago.
    PAYMENT_NOT_FOUND = "PAYMENT_NOT_FOUND"
    OVERBOOKED = "OVERBOOKED"
    CONFLICT = "CONFLICT"
    # Monto, moneda o referencia distintos de los de la cotización.
    MISMATCH = "MISMATCH"
    # ``date_approved`` posterior al vencimiento del link (4.8).
    LATE_APPROVAL = "LATE_APPROVAL"
    # Segundo pago de un adelanto ya pagado: queda en ``REFUND_PENDING`` (9.1).
    DUPLICATE = "DUPLICATE"
    # El pago se aprobó pero el contrato no se pudo generar o enviar (4.6).
    CONTRACT_FAILED = "CONTRACT_FAILED"
    # No se pudo crear el link de pago, o su vigencia dejaba menos de 1 hora (9.1).
    LINK_FAILED = "LINK_FAILED"
    LINK_TOO_SHORT = "LINK_TOO_SHORT"


_REVIEW_REASONS = {
    ManualReviewReason.OVERBOOKED: PaymentAttentionReason.OVERBOOKED,
    ManualReviewReason.CONFLICT: PaymentAttentionReason.CONFLICT,
    ManualReviewReason.MISMATCH: PaymentAttentionReason.MISMATCH,
    ManualReviewReason.LATE_APPROVAL: PaymentAttentionReason.LATE_APPROVAL,
    ManualReviewReason.DUPLICATE: PaymentAttentionReason.DUPLICATE,
}


def attention_for_review(reason: ManualReviewReason | None) -> PaymentAttentionReason:
    """Motivo del aviso para un pago en revisión manual; sin motivo, es una discrepancia."""

    if reason is None:
        return PaymentAttentionReason.MISMATCH
    return _REVIEW_REASONS.get(reason, PaymentAttentionReason.MISMATCH)


@dataclass(frozen=True)
class PaymentAttention:
    reason: PaymentAttentionReason
    quote_id: UUID | None
    payment_id: UUID | None = None
    # Conversación del cliente; si falta, el notificador la busca por la cotización.
    conversation_id: int | None = None
    # Para los casos que pueden repetirse sin registrar nada (un pago que no se pudo guardar y
    # que la consulta periódica vuelve a ver cada minuto): se avisa una sola vez por clave.
    dedup_key: str | None = None
