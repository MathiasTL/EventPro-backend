"""Detalle de Pago."""

from uuid import UUID

from app.application.dtos.payment_dto import PaymentReadDTO
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.application.use_cases.payment.payment_approvability import approval_blocker
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError


class GetPaymentUseCase:
    def __init__(self, payments: IPaymentRepositoryPort) -> None:
        self._payments = payments

    async def execute(self, payment_id: UUID) -> PaymentReadDTO:
        item = await self._payments.get_by_id(payment_id)
        if item is None:
            raise ResourceNotFoundError("Pago no encontrado")
        facts = await self._payments.quote_approval_facts([item.quote_id])
        return PaymentReadDTO.from_entity(
            item, blocker=approval_blocker(item, facts.get(item.quote_id))
        )
