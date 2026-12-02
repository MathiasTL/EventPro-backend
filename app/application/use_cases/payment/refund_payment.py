"""US-12/RF-12: confirmar devolución de un adelanto en reembolso.

El medio de la devolución es opcional: si el encargado no lo indica, es el del pago. Un duplicado
de Mercado Pago se devuelve con ``MERCADO_PAGO`` (punto 8 de la revisión del PR #64). El medio
no se guarda: queda en la respuesta y en el log.
"""

from uuid import UUID

from app.application.dtos.payment_dto import RefundPaymentDTO
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.core.logging import get_logger
from app.domain.entities.payment import PaymentMethod
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError


class RefundPaymentUseCase:
    def __init__(self, payments: IPaymentRepositoryPort) -> None:
        self._payments = payments

    async def execute(
        self, payment_id: UUID, refund_method: PaymentMethod | None = None
    ) -> RefundPaymentDTO:
        payment = await self._payments.get_by_id(payment_id)
        if payment is None:
            raise ResourceNotFoundError("Pago no encontrado")
        payment.confirm_refund()
        await self._payments.save(payment)
        method = refund_method or payment.payment_method
        get_logger("payments").info(
            "payment_refunded",
            payment_id=str(payment.id),
            payment_method=payment.payment_method.value,
            refund_method=method.value,
        )
        return RefundPaymentDTO(
            payment_id=payment.id,
            validation_status=payment.validation_status,
            refund_method=method,
        )
