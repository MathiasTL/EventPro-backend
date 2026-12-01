"""Regla: una cotización tiene a lo sumo un adelanto ``VERIFIED`` (revisión del PR #64).

Un comprobante manual y un pago con el link pueden llegar para la misma cotización. Toda ruta que
verifica o aprueba un adelanto llama a esta guarda antes de cambiar el estado; el índice único
parcial ``uq_payments_verified_advance`` la respalda en PostgreSQL cuando dos verificaciones
corren a la vez sin el candado de la cotización.
"""

from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.domain.entities.payment import Payment, PaymentConcept
from app.domain.exceptions.payment_exceptions import AdvanceAlreadyVerifiedError


async def ensure_no_other_verified_advance(
    payments: IPaymentRepositoryPort, payment: Payment
) -> None:
    """Falla con ``AdvanceAlreadyVerifiedError`` si ya hay otro adelanto verificado."""

    if payment.concept is not PaymentConcept.ADVANCE:
        return
    verified = await payments.find_verified_advance(payment.quote_id)
    if verified is not None and verified.id != payment.id:
        raise AdvanceAlreadyVerifiedError()
