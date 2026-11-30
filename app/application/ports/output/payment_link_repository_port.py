"""Persistencia de los links de pago de Mercado Pago (spec 10); nunca confirma la transacción."""

from collections.abc import Iterable, Sequence
from datetime import date, datetime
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

    async def list_active_for_event_dates(
        self, event_dates: Iterable[date], *, now: datetime, exclude_quote_id: UUID | None = None
    ) -> Sequence[PaymentLink]:
        """Links ``ACTIVE`` y vigentes en ``now`` de cotizaciones con evento en esas fechas."""
