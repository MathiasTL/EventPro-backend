"""¿Se puede aprobar este adelanto desde el panel? (punto 4 de la revisión del PR #64).

Aprobar (verificar o aprobar el sobrecupo) crea o reutiliza el evento de la cotización. Hay casos
en que eso siempre falla y el panel no debería ofrecerlo: la cotización ya no admite el evento
(vencida, cancelada o en otro estado distinto de ``PAYMENT_STARTED`` y sin evento), la cotización
ya tiene otro adelanto verificado, o el pago no está pendiente. En esos casos corresponde
devolverlo o rechazarlo.

La regla no elige entre §4.8 (aceptar un pago aprobado dentro de la vigencia del link aunque se
detecte tarde) y D4 (una cotización vencida no se reabre): es una decisión pendiente del equipo.
"""

from app.application.dtos.payment_dto import ApprovalBlocker, QuoteApprovalFacts
from app.domain.entities.payment import Payment, PaymentConcept, PaymentValidationStatus
from app.domain.entities.quote import QuoteStatus

_PENDING = (
    PaymentValidationStatus.PENDING_VERIFICATION,
    PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL,
)


def approval_blocker(payment: Payment, facts: QuoteApprovalFacts | None) -> ApprovalBlocker | None:
    """``None`` si se puede aprobar; si no, el motivo. ``facts`` es ``None`` sin cotización."""

    if payment.concept is not PaymentConcept.ADVANCE or payment.validation_status not in _PENDING:
        return ApprovalBlocker.PAYMENT_NOT_PENDING
    if facts is None:
        return ApprovalBlocker.QUOTE_NOT_CONVERTIBLE
    if facts.verified_advance_id is not None and facts.verified_advance_id != payment.id:
        return ApprovalBlocker.ADVANCE_ALREADY_VERIFIED
    # Con evento, aprobar lo reutiliza; sin evento solo una cotización PAYMENT_STARTED lo crea.
    if not facts.has_event and facts.status is not QuoteStatus.PAYMENT_STARTED:
        return ApprovalBlocker.QUOTE_NOT_CONVERTIBLE
    return None
