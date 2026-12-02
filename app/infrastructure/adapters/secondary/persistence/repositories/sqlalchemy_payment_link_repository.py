"""Repositorio de links de pago con SQLAlchemy; la transacción es del llamador."""

from collections.abc import Collection, Iterable, Sequence
from datetime import date, datetime, timedelta
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.entities.payment_link import PaymentLink, PaymentLinkStatus
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError
from app.infrastructure.adapters.secondary.persistence.mappers.payment_link_mapper import (
    payment_link_to_domain,
    payment_link_to_model,
)
from app.infrastructure.adapters.secondary.persistence.models.payment_link_model import (
    PaymentLinkModel,
)
from app.infrastructure.adapters.secondary.persistence.models.quote_model import QuoteModel


class SqlAlchemyPaymentLinkRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, link: PaymentLink) -> PaymentLink:
        self._session.add(payment_link_to_model(link))
        await self._session.flush()
        return link

    async def save(self, link: PaymentLink) -> PaymentLink:
        row = await self._session.get(PaymentLinkModel, link.id)
        if row is None:
            raise ResourceNotFoundError("Link de pago no encontrado")
        row.status = link.status.value
        row.voided_at = link.voided_at
        await self._session.flush()
        return link

    async def get_by_quote_id(
        self, quote_id: UUID, *, for_update: bool = False
    ) -> PaymentLink | None:
        query = select(PaymentLinkModel).where(PaymentLinkModel.quote_id == quote_id)
        if for_update:
            query = query.with_for_update()
        row = await self._session.scalar(query.execution_options(populate_existing=True))
        return payment_link_to_domain(row) if row is not None else None

    async def list_pollable(
        self,
        *,
        now: datetime,
        grace: timedelta,
        limit: int,
        exclude: Collection[UUID] = (),
    ) -> Sequence[PaymentLink]:
        query = (
            select(PaymentLinkModel)
            .join(QuoteModel, QuoteModel.id == PaymentLinkModel.quote_id)
            .where(
                # Un link anulado puede haber cobrado antes de vencerse la preferencia.
                PaymentLinkModel.status.in_(
                    [PaymentLinkStatus.ACTIVE.value, PaymentLinkStatus.VOIDED.value]
                ),
                PaymentLinkModel.expires_at > now - grace,
                QuoteModel.status.in_(["PAYMENT_STARTED", "EXPIRED"]),
            )
            # Los nunca consultados primero; luego la consulta más antigua (punto 2 del PR #64).
            .order_by(
                PaymentLinkModel.last_polled_at.asc().nulls_first(),
                PaymentLinkModel.expires_at,
                PaymentLinkModel.id,
            )
            .limit(limit)
        )
        if exclude:
            query = query.where(PaymentLinkModel.id.not_in(list(exclude)))
        rows = await self._session.scalars(query)
        return tuple(payment_link_to_domain(row) for row in rows)

    async def mark_polled(self, link_id: UUID, polled_at: datetime) -> None:
        await self._session.execute(
            update(PaymentLinkModel)
            .where(PaymentLinkModel.id == link_id)
            .values(last_polled_at=polled_at)
        )

    async def list_active_for_event_dates(
        self, event_dates: Iterable[date], *, now: datetime, exclude_quote_id: UUID | None = None
    ) -> Sequence[PaymentLink]:
        dates = sorted(set(event_dates))
        if not dates:
            return ()
        query = (
            select(PaymentLinkModel)
            .join(QuoteModel, QuoteModel.id == PaymentLinkModel.quote_id)
            .where(
                PaymentLinkModel.status == PaymentLinkStatus.ACTIVE.value,
                PaymentLinkModel.expires_at > now,
                QuoteModel.event_date.in_(dates),
            )
            .order_by(PaymentLinkModel.created_at)
        )
        if exclude_quote_id is not None:
            query = query.where(PaymentLinkModel.quote_id != exclude_quote_id)
        rows = await self._session.scalars(query)
        return tuple(payment_link_to_domain(row) for row in rows)
