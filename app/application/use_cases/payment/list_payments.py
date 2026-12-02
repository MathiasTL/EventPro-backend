"""Listados paginados de pagos con filtros."""

from app.application.dtos.payment_dto import PaymentFilters, PaymentPageDTO, PaymentReadDTO
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.application.use_cases.payment.payment_approvability import approval_blocker


class ListPaymentsUseCase:
    def __init__(self, payments: IPaymentRepositoryPort) -> None:
        self._payments = payments

    async def execute(self, filters: PaymentFilters) -> PaymentPageDTO:
        items = await self._payments.list_for_payment(filters)
        total = await self._payments.count_for_payment(filters)
        facts = await self._payments.quote_approval_facts(item.quote_id for item in items)
        return PaymentPageDTO(
            items=[
                PaymentReadDTO.from_entity(
                    item, blocker=approval_blocker(item, facts.get(item.quote_id))
                )
                for item in items
            ],
            page=filters.page,
            page_size=filters.page_size,
            total=total,
        )
