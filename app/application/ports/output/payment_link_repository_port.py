"""Persistencia de los links de pago de Mercado Pago (spec 10); nunca confirma la transacción."""

from typing import Protocol
from uuid import UUID

from app.domain.entities.payment_link import PaymentLink


class IPaymentLinkRepositoryPort(Protocol):
    async def add(self, link: PaymentLink) -> PaymentLink:
        """Inserta el link; una cotización admite uno solo (restricción única)."""

    async def save(self, link: PaymentLink) -> PaymentLink:
        """Guarda el estado mutable (anulación) de un link existente."""

    async def get_by_quote_id(
        self, quote_id: UUID, *, for_update: bool = False
    ) -> PaymentLink | None:
        """El link de la cotización o ``None``; ``for_update`` bloquea la fila."""
