"""Persistencia de los links de pago de Mercado Pago (spec 10); nunca confirma la transacción."""

from collections.abc import Collection, Iterable, Sequence
from datetime import date, datetime, timedelta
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

    async def list_pollable(
        self,
        *,
        now: datetime,
        grace: timedelta,
        limit: int,
        exclude: Collection[UUID] = (),
    ) -> Sequence[PaymentLink]:
        """Links con ``expires_at + grace > now`` cuya cotización espera el pago.

        Incluye las cotizaciones ``EXPIRED`` dentro del margen: un pago aprobado dentro de la
        vigencia del link se acepta aunque se detecte tarde (spec 10, 4.8). Incluye también los
        links ``VOIDED``: Mercado Pago puede aceptar un pago antes de que se aplique el
        vencimiento de la preferencia, y ese pago debe registrarse (queda en ``CONFLICT`` si el
        horario ya no está).

        Primero los nunca consultados y luego por la consulta más antigua (``last_polled_at``),
        así un ciclo que no alcanza a recorrerlos todos sigue en el siguiente donde quedó.
        ``exclude`` deja fuera los ya consultados en este ciclo (páginas siguientes).
        """

    async def mark_polled(self, link_id: UUID, polled_at: datetime) -> None:
        """Registra que el cron consultó el link (``last_polled_at``)."""

    async def list_active_for_event_dates(
        self, event_dates: Iterable[date], *, now: datetime, exclude_quote_id: UUID | None = None
    ) -> Sequence[PaymentLink]:
        """Links ``ACTIVE`` y vigentes en ``now`` de cotizaciones con evento en esas fechas."""
