"""CreatePaymentLink: vigencia (D3), preferencia y "sin link" con motivo, sin lanzar nunca."""

from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal

import pytest
from structlog.testing import capture_logs

from app.application.use_cases.payment.create_payment_link import (
    CreatePaymentLink,
    NoLinkReason,
)
from app.domain.entities.payment_link import PaymentLinkStatus
from app.domain.entities.quote import Quote, QuoteStatus
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from tests.mercado_pago_support import (
    NOW,
    FixedClock,
    InMemoryMercadoPagoUnitOfWork,
    make_link,
    make_quote,
)


def _setup(
    quote: Quote | None = None,
) -> tuple[CreatePaymentLink, InMemoryMercadoPagoUnitOfWork, FakePaymentGatewayAdapter, Quote]:
    quote = quote or make_quote(status=QuoteStatus.SENT)
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote)
    gateway = FakePaymentGatewayAdapter()
    return CreatePaymentLink(gateway, uow, FixedClock()), uow, gateway, quote


async def test_creates_the_preference_stores_the_link_and_starts_the_payment() -> None:
    use_case, uow, gateway, quote = _setup()

    result = await use_case.execute(quote.id)

    assert result.created and result.reason is None
    link = result.link
    assert link is not None and link.status is PaymentLinkStatus.ACTIVE
    assert link.expires_at == quote.expires_at
    assert uow.state.links[quote.id] == link
    assert uow.state.quotes[quote.id].status is QuoteStatus.PAYMENT_STARTED
    (preference,) = gateway.preferences.values()
    assert link.preference_id == preference.preference_id
    assert preference.request.amount.amount == Decimal("10.00")
    assert preference.request.expires_at == link.expires_at
    assert preference.request.description == "Adelanto del evento del 20/12/2026"


async def test_the_link_expires_24_hours_before_a_close_event() -> None:
    # Evento el 2/12 a las 20:00 de Lima (3/12 01:00 UTC): vence el 2/12 a la 01:00 UTC.
    use_case, _, _, quote = _setup(
        make_quote(status=QuoteStatus.SENT, event_date=date(2026, 12, 2), event_time=time(20, 0))
    )
    result = await use_case.execute(quote.id)
    assert result.link is not None
    assert result.link.expires_at == datetime(2026, 12, 2, 1, 0, tzinfo=UTC)


async def test_an_already_started_quote_keeps_its_state() -> None:
    use_case, uow, _, quote = _setup(make_quote(status=QuoteStatus.PAYMENT_STARTED))
    assert (await use_case.execute(quote.id)).created
    assert uow.state.quotes[quote.id].status is QuoteStatus.PAYMENT_STARTED


async def test_an_active_link_is_returned_without_calling_mercado_pago() -> None:
    use_case, uow, gateway, quote = _setup()
    existing = make_link(quote)
    uow.state.links[quote.id] = existing
    result = await use_case.execute(quote.id)
    assert result.link == existing
    assert gateway.calls == []


async def test_a_voided_or_expired_link_is_not_recreated() -> None:
    use_case, uow, gateway, quote = _setup()
    link = make_link(quote)
    link.void(NOW - timedelta(minutes=1))
    uow.state.links[quote.id] = link
    result = await use_case.execute(quote.id)
    assert result == type(result)(None, NoLinkReason.LINK_CLOSED)
    assert gateway.calls == []


@pytest.mark.parametrize(
    ("error", "reason", "event"),
    [
        (
            PaymentGatewayUnavailableError("500"),
            NoLinkReason.GATEWAY_UNAVAILABLE,
            "payment_link_gateway_unavailable",
        ),
        (
            PaymentGatewayRejectedError("400"),
            NoLinkReason.GATEWAY_REJECTED,
            "payment_link_gateway_rejected",
        ),
    ],
)
async def test_mercado_pago_failures_leave_the_quote_untouched(
    error: Exception, reason: NoLinkReason, event: str
) -> None:
    use_case, uow, gateway, quote = _setup()
    gateway.fail_with = error

    with capture_logs() as logs:
        result = await use_case.execute(quote.id)

    assert result.link is None and result.reason is reason
    assert uow.state.links == {}
    assert uow.state.quotes[quote.id].status is QuoteStatus.SENT
    assert [entry["event"] for entry in logs] == [event, "payment_link_not_created"]


async def test_without_gateway_no_link_is_created() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quote = uow.add_quote(make_quote(status=QuoteStatus.SENT))
    result = await CreatePaymentLink(None, uow, FixedClock()).execute(quote.id)
    assert result.reason is NoLinkReason.GATEWAY_DISABLED
    assert uow.state.commits == 0


async def test_short_validity_creates_no_link() -> None:
    use_case, uow, gateway, quote = _setup(
        make_quote(status=QuoteStatus.SENT, expires_at=NOW + timedelta(minutes=59))
    )
    result = await use_case.execute(quote.id)
    assert result.reason is NoLinkReason.VALIDITY_TOO_SHORT
    assert gateway.calls == [] and uow.state.links == {}


async def test_custom_minimum_validity_is_honoured() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quote = uow.add_quote(
        make_quote(status=QuoteStatus.SENT, expires_at=NOW + timedelta(minutes=20))
    )
    use_case = CreatePaymentLink(
        FakePaymentGatewayAdapter(), uow, FixedClock(), min_validity=timedelta(minutes=15)
    )
    assert (await use_case.execute(quote.id)).created


async def test_unknown_and_closed_quotes() -> None:
    use_case, uow, _, quote = _setup(make_quote(status=QuoteStatus.EXPIRED))
    assert (await use_case.execute(quote.id)).reason is NoLinkReason.QUOTE_NOT_OPEN
    assert (await use_case.execute(make_quote().id)).reason is NoLinkReason.QUOTE_NOT_FOUND


async def test_quote_cancelled_while_creating_the_preference() -> None:
    use_case, uow, gateway, quote = _setup()
    original = gateway.create_preference

    async def cancel_meanwhile(request):  # type: ignore[no-untyped-def]
        uow.state.quotes[quote.id].cancel("El cliente desistió")
        return await original(request)

    gateway.create_preference = cancel_meanwhile  # type: ignore[method-assign]
    result = await use_case.execute(quote.id)
    assert result.reason is NoLinkReason.QUOTE_NOT_OPEN
    assert uow.state.links == {}


async def test_a_concurrent_creation_returns_the_stored_link() -> None:
    use_case, uow, gateway, quote = _setup()
    original = gateway.create_preference
    stored = make_link(quote)

    async def store_meanwhile(request):  # type: ignore[no-untyped-def]
        uow.state.links[quote.id] = stored
        return await original(request)

    gateway.create_preference = store_meanwhile  # type: ignore[method-assign]
    assert (await use_case.execute(quote.id)).link == stored


async def test_unexpected_errors_never_escape() -> None:
    use_case, uow, gateway, quote = _setup()
    gateway.create_preference = None  # type: ignore[assignment]  # provoca un TypeError

    with capture_logs() as logs:
        result = await use_case.execute(quote.id)

    assert result.reason is NoLinkReason.UNEXPECTED_ERROR
    assert logs[0] == {
        "event": "payment_link_failed",
        "quote_id": str(quote.id),
        "error_type": "TypeError",
        "log_level": "error",
    }
