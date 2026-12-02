"""Anula los links de pago que el evento recién creado deja sin cupo (spec 10, 4.4).

Tras convertir una cotización, los links ``ACTIVE`` de cotizaciones con evento cercano se evalúan
de nuevo, ya con el evento nuevo contado. Los que dan ``CONFLICT`` pasan a ``VOIDED``; los que
solo quedan en sobrecupo siguen abiertos, porque el encargado puede aprobarlos. El vencimiento de
la preferencia en Mercado Pago es de mejor esfuerzo: si falla, el link sigue anulado y un pago que
llegue en la carrera se resuelve por la revalidación de cupo de ``ProcessMercadoPagoPayment``.

Nunca lanza. Devuelve los ids de las cotizaciones cuyo link se anuló, para avisar al cliente
(el aviso con alternativas se envía desde el bot, fase 5).
"""

from datetime import datetime, timedelta
from uuid import UUID

from app.application.dtos.availability_dto import AvailabilityRequest, AvailabilityStatus
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.mercado_pago_unit_of_work_port import (
    MercadoPagoTransaction,
    MercadoPagoUnitOfWork,
)
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.core.logging import get_logger
from app.domain.entities.payment_link import PaymentLink
from app.domain.entities.quote import QuoteStatus

# Un show que cruza la medianoche puede chocar con eventos del día anterior o siguiente.
_NEIGHBOUR_DAYS = (timedelta(days=-1), timedelta(0), timedelta(days=1))


class VoidConflictingPaymentLinks:
    def __init__(
        self,
        unit_of_work: MercadoPagoUnitOfWork,
        gateway: IPaymentGatewayPort | None,
        clock: IClockPort,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._gateway = gateway
        self._clock = clock

    async def execute(self, converted_quote_id: UUID) -> tuple[UUID, ...]:
        log = get_logger("mercado_pago")
        now = self._clock.utcnow()
        try:
            voided = await self._void(converted_quote_id, now)
        except Exception as exc:  # noqa: BLE001 - el pago ya quedó verificado y confirmado.
            log.error(
                "payment_links_void_failed",
                quote_id=str(converted_quote_id),
                error_type=type(exc).__name__,
            )
            return ()
        for link in voided:
            log.info("payment_link_voided", quote_id=str(link.quote_id))
            await self._expire(link, now)
        return tuple(link.quote_id for link in voided)

    async def _void(self, converted_quote_id: UUID, now: datetime) -> list[PaymentLink]:
        async with self._unit_of_work() as tx:
            quote = await tx.quotes.get_by_id(converted_quote_id)
            if quote is None:
                return []
            candidates = await tx.payment_links.list_active_for_event_dates(
                [quote.event_date + delta for delta in _NEIGHBOUR_DAYS],
                now=now,
                exclude_quote_id=converted_quote_id,
            )
            voided: list[PaymentLink] = []
            for candidate in candidates:
                link = await self._void_if_conflicting(tx, candidate.quote_id, now)
                if link is not None:
                    voided.append(link)
            return voided

    @staticmethod
    async def _void_if_conflicting(
        tx: MercadoPagoTransaction, quote_id: UUID, now: datetime
    ) -> PaymentLink | None:
        # Bajo el candado de disponibilidad: el cupo no cambia mientras se decide.
        quote = await tx.quote_store.lock_quote(quote_id)
        if quote is None or quote.status is not QuoteStatus.PAYMENT_STARTED:
            return None
        link = await tx.payment_links.get_by_quote_id(quote_id, for_update=True)
        if link is None or not link.is_active_at(now):
            return None
        package = await tx.catalog.get_package(quote.package_id)
        if package is None:
            return None
        capacity = await tx.availability.check_availability(
            AvailabilityRequest(
                quote.event_date, quote.event_time, package.duration_minutes, quote.package_id
            )
        )
        if capacity.status is not AvailabilityStatus.CONFLICT:
            return None
        link.void(now)
        await tx.payment_links.save(link)
        return link

    async def _expire(self, link: PaymentLink, now: datetime) -> None:
        if self._gateway is None:
            return
        try:
            await self._gateway.expire_preference(link.preference_id, at=now)
        except Exception as exc:  # noqa: BLE001 - mejor esfuerzo; el link ya está anulado.
            get_logger("mercado_pago").warning(
                "payment_link_expire_failed",
                quote_id=str(link.quote_id),
                error_type=type(exc).__name__,
            )
