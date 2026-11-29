"""Listados paginados de pagos con filtros."""

from app.application.dtos.payment_dto import PaymentFilters, PaymentPageDTO, PaymentReadDTO
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort


class ListPaymentsUseCase:
    def __init__(self, payments: IPaymentRepositoryPort) -> None:
        self._payments = payments

    async def execute(self, filters: PaymentFilters) -> PaymentPageDTO:
        items = await self._payments.list_for_payment(filters)
        total = await self._payments.count_for_payment(filters)
        return PaymentPageDTO(
            items=[PaymentReadDTO.from_entity(item) for item in items],
            page=filters.page,
            page_size=filters.page_size,
            total=total,
        )
