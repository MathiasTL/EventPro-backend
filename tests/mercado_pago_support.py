"""Dobles en memoria de la unidad de trabajo de Mercado Pago para pruebas unitarias (spec 10)."""

from collections.abc import AsyncIterator, Collection, Iterable, Sequence
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.application.dtos.availability_dto import AvailabilityResult, AvailabilityStatus
from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoTransaction
from app.application.ports.output.quote_event_port import ONLY_AVAILABLE, QuoteEventResult
from app.application.services.audit_service import AuditService
from app.domain.entities.payment import Payment, PaymentConcept, PaymentValidationStatus
from app.domain.entities.payment_link import PaymentLink, PaymentLinkStatus
from app.domain.entities.quote import Quote, QuoteSource, QuoteStatus
from app.domain.value_objects.liquidation import Liquidation
from app.domain.value_objects.money import Money

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
ADVANCE = Decimal("10.00")


class FixedClock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def utcnow(self) -> datetime:
        return self.now


def make_quote(
    *,
    status: QuoteStatus = QuoteStatus.PAYMENT_STARTED,
    event_date: date = date(2026, 12, 20),
    event_time: time = time(16, 0),
    expires_at: datetime = NOW + timedelta(hours=24),
    package_id: UUID | None = None,
) -> Quote:
    zero, total = Money.zero(), Money(Decimal("100"))
    return Quote(
        client_id=uuid4(),
        source=QuoteSource.WHATSAPP,
        event_date=event_date,
        event_time=event_time,
        location_address="Av. Principal 123",
        location_district="Lima",
        package_id=package_id or uuid4(),
        liquidation=Liquidation(
            services_subtotal=total,
            mobility_amount=zero,
            total_amount=total,
            advance_amount=Money(ADVANCE),
            pending_balance=Money(Decimal("90")),
            balance_services=Money(Decimal("90")),
            balance_mobility=zero,
        ),
        sent_at=NOW - timedelta(hours=1),
        expires_at=expires_at,
        status=status,
    )


def make_link(quote: Quote, **changes: Any) -> PaymentLink:
    values: dict[str, Any] = {
        "quote_id": quote.id,
        "preference_id": f"pref-{quote.id.hex[:8]}",
        "checkout_url": "https://www.mercadopago.com.pe/checkout/v1/redirect?pref_id=x",
        "expires_at": NOW + timedelta(hours=2),
    }
    values.update(changes)
    return PaymentLink(**values)


@dataclass
class InMemoryState:
    """Estado compartido entre transacciones; cada una trabaja sobre copias (aislamiento)."""

    quotes: dict[UUID, Quote] = field(default_factory=dict)
    payments: dict[UUID, Payment] = field(default_factory=dict)
    links: dict[UUID, PaymentLink] = field(default_factory=dict)
    # link_id -> última consulta del cron (``last_polled_at``).
    polled_at: dict[UUID, datetime] = field(default_factory=dict)
    events: dict[UUID, UUID] = field(default_factory=dict)  # quote_id -> event_id
    audit: list[Any] = field(default_factory=list)
    availability: dict[UUID, AvailabilityStatus] = field(default_factory=dict)
    # Conversación de cada cotización y mensajes encolados (cotización, texto) por transacción.
    conversations: dict[UUID, int] = field(default_factory=dict)
    outbox: list[tuple[UUID, str]] = field(default_factory=list)
    # Eventos con contrato emitido (``issue_for_event`` terminó sin error).
    contracted: set[UUID] = field(default_factory=set)
    commits: int = 0


class _ClientMessages:
    """Outbox de la transacción: solo queda si el bloque termina sin error."""

    def __init__(self, state: InMemoryState) -> None:
        self._state = state

    async def send(self, quote_id: UUID, text: str) -> int | None:
        conversation_id = self._state.conversations.get(quote_id)
        if conversation_id is None:
            return None
        self._state.outbox.append((quote_id, text))
        return conversation_id


class _Payments:
    def __init__(self, state: InMemoryState) -> None:
        self._state = state

    async def save(self, payment: Payment) -> Payment:
        self._state.payments[payment.id] = payment
        return payment

    async def get_by_id(self, payment_id: UUID) -> Payment | None:
        return self._state.payments.get(payment_id)

    async def find_verified_advance(self, quote_id: UUID) -> Payment | None:
        for payment in self._state.payments.values():
            if (
                payment.quote_id == quote_id
                and payment.concept is PaymentConcept.ADVANCE
                and payment.validation_status is PaymentValidationStatus.VERIFIED
            ):
                return payment
        return None

    async def lacks_contract(self, event_id: UUID) -> bool:
        return event_id in self._state.events.values() and event_id not in self._state.contracted

    async def list_verified_mercado_pago_without_contract(
        self, *, since: datetime, limit: int
    ) -> Sequence[Payment]:
        found = [
            payment
            for payment in self._state.payments.values()
            if payment.is_mercado_pago
            and payment.validation_status is PaymentValidationStatus.VERIFIED
            and payment.verified_at is not None
            and payment.verified_at >= since
            and payment.event_id is not None
            and await self.lacks_contract(payment.event_id)
        ]
        return sorted(found, key=lambda payment: payment.verified_at or since)[:limit]

    async def get_by_mp_payment_id(self, mp_payment_id: str) -> Payment | None:
        for payment in self._state.payments.values():
            if payment.mp_payment_id == mp_payment_id:
                return payment
        return None

    async def insert_if_absent(self, payment: Payment) -> bool:
        if await self.get_by_mp_payment_id(payment.mp_payment_id or "") is not None:
            return False
        self._state.payments[payment.id] = payment
        return True


class _Links:
    def __init__(self, state: InMemoryState) -> None:
        self._state = state

    async def add(self, link: PaymentLink) -> PaymentLink:
        self._state.links[link.quote_id] = link
        return link

    async def save(self, link: PaymentLink) -> PaymentLink:
        self._state.links[link.quote_id] = link
        return link

    async def get_by_quote_id(
        self, quote_id: UUID, *, for_update: bool = False
    ) -> PaymentLink | None:
        return self._state.links.get(quote_id)

    async def list_pollable(
        self,
        *,
        now: datetime,
        grace: timedelta,
        limit: int,
        exclude: Collection[UUID] = (),
    ) -> Sequence[PaymentLink]:
        open_statuses = (QuoteStatus.PAYMENT_STARTED, QuoteStatus.EXPIRED)
        found = [
            link
            for link in self._state.links.values()
            if link.status in (PaymentLinkStatus.ACTIVE, PaymentLinkStatus.VOIDED)
            and link.expires_at > now - grace
            and self._state.quotes[link.quote_id].status in open_statuses
            and link.id not in exclude
        ]

        def order(link: PaymentLink) -> tuple[bool, datetime, datetime, str]:
            polled = self._state.polled_at.get(link.id)
            return (polled is not None, polled or now, link.expires_at, str(link.id))

        return sorted(found, key=order)[:limit]

    async def mark_polled(self, link_id: UUID, polled_at: datetime) -> None:
        self._state.polled_at[link_id] = polled_at

    async def list_active_for_event_dates(
        self, event_dates: Iterable[date], *, now: datetime, exclude_quote_id: UUID | None = None
    ) -> Sequence[PaymentLink]:
        dates = set(event_dates)
        return [
            link
            for link in self._state.links.values()
            if link.status is PaymentLinkStatus.ACTIVE
            and link.expires_at > now
            and link.quote_id != exclude_quote_id
            and self._state.quotes[link.quote_id].event_date in dates
        ]


class _Quotes:
    def __init__(self, state: InMemoryState) -> None:
        self._state = state

    async def get_by_id(self, quote_id: UUID) -> Quote | None:
        return self._state.quotes.get(quote_id)

    async def get_by_id_for_update(self, quote_id: UUID) -> Quote | None:
        return self._state.quotes.get(quote_id)

    async def save(self, quote: Quote) -> Quote:
        self._state.quotes[quote.id] = quote
        return quote

    async def lock_quote(self, quote_id: UUID) -> Quote | None:
        return self._state.quotes.get(quote_id)


class FakeQuoteEvents:
    """Imita ``EnsureQuoteEvent`` con el cupo configurado en ``state.availability``."""

    def __init__(self, state: InMemoryState) -> None:
        self._state = state
        self.calls: list[dict[str, Any]] = []

    async def ensure_event(
        self,
        quote_id: UUID,
        *,
        check_availability: bool = True,
        accept: frozenset[AvailabilityStatus] = ONLY_AVAILABLE,
    ) -> QuoteEventResult:
        self.calls.append({"check_availability": check_availability, "accept": accept})
        if quote_id in self._state.events:
            return QuoteEventResult(self._state.events[quote_id], None)
        status = None
        if check_availability:
            status = self._state.availability.get(quote_id, AvailabilityStatus.AVAILABLE)
            if status not in accept:
                return QuoteEventResult(None, status)
        event_id = uuid5(NAMESPACE_URL, f"eventpro:quote-event:{quote_id}")
        self._state.events[quote_id] = event_id
        self._state.quotes[quote_id].convert()
        return QuoteEventResult(event_id, status)


class _Contracts:
    """Delega en el mock compartido y anota el contrato emitido en la transacción."""

    def __init__(self, state: InMemoryState, mock: AsyncMock) -> None:
        self._state = state
        self._mock = mock

    async def prepare_payment_event(self, event_id: UUID, quote_id: UUID) -> None:
        await self._mock.prepare_payment_event(event_id, quote_id)

    async def issue_for_event(self, event_id: UUID, user_id: UUID | None = None) -> Any:
        contract = await self._mock.issue_for_event(event_id, user_id)
        self._state.contracted.add(event_id)
        return contract


class InMemoryMercadoPagoUnitOfWork:
    """Cada transacción trabaja sobre una copia; solo un bloque sin error publica sus cambios."""

    def __init__(self, state: InMemoryState | None = None) -> None:
        self.state = state or InMemoryState()
        self.contracts = AsyncMock()
        self.audit_port = AsyncMock()
        self.catalog = SimpleNamespace(
            get_package=AsyncMock(return_value=SimpleNamespace(duration_minutes=90))
        )
        self.quote_events: FakeQuoteEvents | None = None

    def __call__(self) -> Any:
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[MercadoPagoTransaction]:
        working = deepcopy(self.state)
        quotes = _Quotes(working)
        self.quote_events = FakeQuoteEvents(working)

        async def check(request: Any) -> AvailabilityResult:
            for quote in working.quotes.values():
                if quote.package_id == request.package_id:
                    status = working.availability.get(quote.id, AvailabilityStatus.AVAILABLE)
                    return AvailabilityResult(status)
            return AvailabilityResult(AvailabilityStatus.AVAILABLE)

        tx = MercadoPagoTransaction(
            payments=_Payments(working),  # type: ignore[arg-type]
            payment_links=_Links(working),  # type: ignore[arg-type]
            quotes=quotes,  # type: ignore[arg-type]
            quote_store=quotes,  # type: ignore[arg-type]
            quote_events=self.quote_events,
            contracts=_Contracts(working, self.contracts),  # type: ignore[arg-type]
            audit=AuditService(self.audit_port),
            availability=SimpleNamespace(check_availability=AsyncMock(side_effect=check)),  # type: ignore[arg-type]
            catalog=self.catalog,  # type: ignore[arg-type]
            client_messages=_ClientMessages(working),
        )
        yield tx
        working.commits = self.state.commits + 1
        self.state.__dict__.update(working.__dict__)

    def add_quote(self, quote: Quote, *, link: PaymentLink | None = None) -> Quote:
        self.state.quotes[quote.id] = quote
        if link is not None:
            self.state.links[quote.id] = link
        return quote
