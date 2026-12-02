from typing import Protocol
from uuid import UUID

from app.application.dtos.payment_link_dto import PaymentCheckResult, PaymentLinkResult


class ICreatePaymentLinkPort(Protocol):
    async def execute(self, quote_id: UUID) -> PaymentLinkResult:
        """Crea el link de pago del adelanto; nunca lanza: sin link, el resultado dice por qué."""


class ICheckPaymentPort(Protocol):
    async def execute(self, quote_id: UUID) -> PaymentCheckResult:
        """Busca en Mercado Pago un pago aprobado de la cotización y lo procesa ("ya pagué")."""
