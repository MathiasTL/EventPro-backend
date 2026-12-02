"""PollMercadoPagoPayments: respaldo de las notificaciones (spec 10, 4.2 y 4.8)."""

from collections.abc import Sequence
from datetime import timedelta
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from app.application.dtos.payment_gateway_dto import GatewayPayment
from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.use_cases.payment.poll_mercado_pago_payments import (
    PollMercadoPagoPayments,
    PollSummary,
)
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
)
from app.application.use_cases.quote.expire_due_quotes import ExpireDueQuotesUseCase
from app.domain.entities.payment_link import PaymentLinkStatus
from app.domain.entities.quote import Quote, QuoteStatus
from app.domain.exceptions.payment_gateway_exceptions import PaymentGatewayUnavailableError
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from tests.mercado_pago_support import (
    ADVANCE,
    NOW,
    FixedClock,
    InMemoryMercadoPagoUnitOfWork,
    make_link,
    make_quote,
)

GRACE = timedelta(minutes=5)


class RecordingNotifier:
    def __init__(self) -> None:
        self.outcomes: list[ProcessOutcome] = []
        self.voided: list[UUID] = []

    async def notify_outcome(self, outcome: ProcessOutcome) -> None:
        self.outcomes.append(outcome)

    async def notify_voided_links(self, quote_ids: Sequence[UUID]) -> None:
        self.voided.extend(quote_ids)


class FlakyGateway(FakePaymentGatewayAdapter):
    """Falla al buscar los pagos de una cotización y responde bien las demás."""

    def __init__(self, failing_quote: UUID) -> None:
        super().__init__()
        self.failing_quote = failing_quote

    async def search_payments(self, external_reference: str) -> Sequence[GatewayPayment]:
        if external_reference == str(self.failing_quote):
            raise PaymentGatewayUnavailableError("500")
        return await super().search_payments(external_reference)


def _poller(
    uow: InMemoryMercadoPagoUnitOfWork,
    gateway: FakePaymentGatewayAdapter | None,
    notifier: RecordingNotifier | None = None,
    **options: int,
) -> PollMercadoPagoPayments:
    clock = FixedClock()
    return PollMercadoPagoPayments(
        gateway,
        uow,
        ProcessMercadoPagoPayment(gateway, uow, clock),
        clock,
        grace=GRACE,
        notifier=notifier,
        **options,
    )


def _with_link(uow: InMemoryMercadoPagoUnitOfWork, quote: Quote, **link_changes: object) -> Quote:
    return uow.add_quote(quote, link=make_link(quote, **link_changes))


def _pay(gateway: FakePaymentGatewayAdapter, quote: Quote, **changes: object) -> None:
    values: dict = {"quote_id": quote.id, "amount": ADVANCE, "date_approved": NOW}
    values.update(changes)
    gateway.add_payment(**values)


async def test_an_empty_batch_does_nothing() -> None:
    uow, gateway = InMemoryMercadoPagoUnitOfWork(), FakePaymentGatewayAdapter()
    assert await _poller(uow, gateway).execute() == PollSummary()
    assert gateway.calls == []


async def test_an_approved_payment_is_processed_and_the_client_notified() -> None:
    uow, gateway, notifier = (
        InMemoryMercadoPagoUnitOfWork(),
        FakePaymentGatewayAdapter(),
        RecordingNotifier(),
    )
    quote = _with_link(uow, make_quote())
    _pay(gateway, quote)

    summary = await _poller(uow, gateway, notifier).execute()

    assert summary == PollSummary(checked=1, processed=1, failed=0)
    assert uow.state.quotes[quote.id].status is QuoteStatus.CONVERTED
    (outcome,) = notifier.outcomes
    assert outcome.status is ProcessStatus.VERIFIED and outcome.quote_id == quote.id


async def test_the_next_cycle_skips_the_converted_quote() -> None:
    uow, gateway, notifier = (
        InMemoryMercadoPagoUnitOfWork(),
        FakePaymentGatewayAdapter(),
        RecordingNotifier(),
    )
    quote = _with_link(uow, make_quote())
    _pay(gateway, quote)
    poller = _poller(uow, gateway, notifier)
    await poller.execute()

    assert await poller.execute() == PollSummary()
    assert len(notifier.outcomes) == 1


async def test_payments_that_are_not_approved_are_ignored() -> None:
    uow, gateway, notifier = (
        InMemoryMercadoPagoUnitOfWork(),
        FakePaymentGatewayAdapter(),
        RecordingNotifier(),
    )
    quote = _with_link(uow, make_quote())
    _pay(gateway, quote, status="pending", date_approved=None)

    summary = await _poller(uow, gateway, notifier).execute()

    assert summary == PollSummary(checked=1, processed=0, failed=0)
    assert notifier.outcomes == [] and uow.state.payments == {}


async def test_an_error_in_one_quote_does_not_stop_the_batch() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    broken = _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=30))
    healthy = _with_link(uow, make_quote())
    gateway = FlakyGateway(broken.id)
    _pay(gateway, healthy)
    notifier = RecordingNotifier()

    with capture_logs() as logs:
        summary = await _poller(uow, gateway, notifier).execute()

    assert summary == PollSummary(checked=2, processed=1, failed=1)
    assert uow.state.quotes[healthy.id].status is QuoteStatus.CONVERTED
    failure = next(entry for entry in logs if entry["event"] == "mercado_pago_poll_failed")
    assert failure["quote_id"] == str(broken.id)
    assert failure["error_type"] == "PaymentGatewayUnavailableError"


async def test_mercado_pago_failing_while_processing_counts_as_a_failure() -> None:
    uow, gateway = InMemoryMercadoPagoUnitOfWork(), FakePaymentGatewayAdapter()
    quote = _with_link(uow, make_quote())
    _pay(gateway, quote)

    async def down(mp_payment_id: str) -> GatewayPayment | None:
        raise PaymentGatewayUnavailableError("500")

    gateway.get_payment = down  # type: ignore[method-assign]
    assert (await _poller(uow, gateway).execute()).failed == 1


async def test_without_adapter_nothing_is_queried() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    _with_link(uow, make_quote())
    assert await _poller(uow, None).execute() == PollSummary()
    assert uow.state.commits == 0


async def test_links_beyond_the_margin_or_of_closed_quotes_are_not_polled() -> None:
    uow, gateway = InMemoryMercadoPagoUnitOfWork(), FakePaymentGatewayAdapter()
    _with_link(uow, make_quote(), expires_at=NOW - GRACE - timedelta(seconds=1))
    voided_late = _with_link(uow, make_quote(), expires_at=NOW - GRACE - timedelta(seconds=1))
    uow.state.links[voided_late.id].void(NOW - timedelta(hours=1))
    _with_link(uow, make_quote(status=QuoteStatus.CONVERTED))
    _with_link(uow, make_quote(status=QuoteStatus.CANCELLED))

    assert (await _poller(uow, gateway).execute()).checked == 0


async def test_a_voided_link_is_still_polled_within_the_margin() -> None:
    """Mercado Pago puede cobrar antes de aplicar el vencimiento de la preferencia anulada."""

    uow, gateway = InMemoryMercadoPagoUnitOfWork(), FakePaymentGatewayAdapter()
    voided = _with_link(uow, make_quote())
    uow.state.links[voided.id].void(NOW - timedelta(minutes=1))

    assert (await _poller(uow, gateway).execute()).checked == 1
    assert uow.state.links[voided.id].status is PaymentLinkStatus.VOIDED


async def test_an_expired_quote_within_the_margin_is_still_polled() -> None:
    """4.8: el pago se aprobó dentro de la vigencia del link y se detecta después."""

    uow, gateway, notifier = (
        InMemoryMercadoPagoUnitOfWork(),
        FakePaymentGatewayAdapter(),
        RecordingNotifier(),
    )
    quote = _with_link(
        uow, make_quote(status=QuoteStatus.EXPIRED), expires_at=NOW - timedelta(minutes=2)
    )
    _pay(gateway, quote, date_approved=NOW - timedelta(minutes=3))

    summary = await _poller(uow, gateway, notifier).execute()

    assert summary.checked == 1
    # La cotización vencida no se reabre: el pago queda en revisión manual (D4).
    assert notifier.outcomes[0].status is ProcessStatus.MANUAL_REVIEW


async def test_the_batch_size_is_a_page_and_a_cycle_walks_every_page() -> None:
    uow, gateway = InMemoryMercadoPagoUnitOfWork(), FakePaymentGatewayAdapter()
    for minutes in (10, 20, 30):
        _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=minutes))
    summary = await _poller(uow, gateway, batch_size=2).execute()
    assert summary == PollSummary(checked=3)
    assert gateway.calls == ["search_payments"] * 3
    assert len(uow.state.polled_at) == 3


async def test_never_polled_links_go_first_and_then_the_oldest_poll() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    soon = _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=10))
    later = _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=50))
    new = _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=90))
    links = uow.state.links
    uow.state.polled_at[links[soon.id].id] = NOW - timedelta(minutes=1)
    uow.state.polled_at[links[later.id].id] = NOW - timedelta(minutes=5)

    async with uow() as tx:
        page = await tx.payment_links.list_pollable(now=NOW, grace=GRACE, limit=10)

    assert [link.quote_id for link in page] == [new.id, later.id, soon.id]


async def test_a_failing_link_is_marked_polled_and_does_not_block_the_rest() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    broken = _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=5))
    _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=30))
    gateway = FlakyGateway(broken.id)

    summary = await _poller(uow, gateway).execute()

    assert (summary.checked, summary.failed) == (2, 1)
    assert uow.state.links[broken.id].id in uow.state.polled_at


async def test_the_cycle_stops_when_its_time_is_over() -> None:
    uow, gateway = InMemoryMercadoPagoUnitOfWork(), FakePaymentGatewayAdapter()
    for minutes in (10, 20, 30):
        _with_link(uow, make_quote(), expires_at=NOW + timedelta(minutes=minutes))
    ticks = iter([0.0, 0.0, 0.0, 5.0, 11.0])
    poller = PollMercadoPagoPayments(
        gateway,
        uow,
        ProcessMercadoPagoPayment(gateway, uow, FixedClock()),
        FixedClock(),
        grace=GRACE,
        time_budget=timedelta(seconds=10),
        monotonic=lambda: next(ticks),
    )

    with capture_logs() as logs:
        summary = await poller.execute()

    assert summary == PollSummary(checked=2, pending=True)
    assert any(entry["event"] == "mercado_pago_poll_time_budget_exhausted" for entry in logs)


def test_the_batch_size_must_be_positive() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        _poller(InMemoryMercadoPagoUnitOfWork(), None, batch_size=0)


def test_the_time_budget_must_be_positive() -> None:
    with pytest.raises(ValueError, match="time_budget"):
        PollMercadoPagoPayments(
            None,
            InMemoryMercadoPagoUnitOfWork(),
            ProcessMercadoPagoPayment(None, InMemoryMercadoPagoUnitOfWork(), FixedClock()),
            FixedClock(),
            grace=GRACE,
            time_budget=timedelta(0),
        )


# --- ExpireDueQuotes con margen -------------------------------------------------------------------


async def test_expire_due_quotes_passes_the_link_margin() -> None:
    quotes = AsyncMock()
    quotes.find_due.return_value = ()
    await ExpireDueQuotesUseCase(quotes, FixedClock(), link_grace=GRACE).execute()
    quotes.find_due.assert_awaited_once_with(NOW, link_grace=GRACE)


def test_expire_due_quotes_rejects_a_negative_margin() -> None:
    with pytest.raises(ValueError, match="link_grace"):
        ExpireDueQuotesUseCase(AsyncMock(), FixedClock(), link_grace=timedelta(minutes=-1))
