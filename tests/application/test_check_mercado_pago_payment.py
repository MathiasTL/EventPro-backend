"""CheckMercadoPagoPayment: el "ya pagué" busca, procesa y resume lo encontrado (4.2, 4.7, 4.8)."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.payment_link_dto import PaymentCheckResult, PaymentCheckStatus
from app.application.use_cases.payment.check_mercado_pago_payment import CheckMercadoPagoPayment
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
)
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.domain.entities.quote import Quote, QuoteStatus
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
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


def _setup(
    quote: Quote | None = None,
) -> tuple[
    CheckMercadoPagoPayment, InMemoryMercadoPagoUnitOfWork, FakePaymentGatewayAdapter, Quote
]:
    quote = quote or make_quote()
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=make_link(quote))
    gateway = FakePaymentGatewayAdapter()
    clock = FixedClock()
    process = ProcessMercadoPagoPayment(gateway, uow, clock)
    return CheckMercadoPagoPayment(gateway, process, uow, clock), uow, gateway, quote


def _pay(gateway: FakePaymentGatewayAdapter, quote: Quote, **changes: object) -> None:
    values: dict = {"quote_id": quote.id, "amount": ADVANCE, "date_approved": NOW}
    values.update(changes)
    gateway.add_payment(**values)


async def test_an_approved_payment_is_processed_and_approved() -> None:
    check, uow, gateway, quote = _setup()
    _pay(gateway, quote)

    result = await check.execute(quote.id)

    assert result == PaymentCheckResult(PaymentCheckStatus.APPROVED)
    assert result.found
    assert uow.state.quotes[quote.id].status is QuoteStatus.CONVERTED
    assert gateway.calls[0] == "search_payments"


async def test_asking_again_reports_that_it_was_already_approved() -> None:
    """El aviso "Pago aprobado" ya salió: la segunda vez el bot no lo repite."""

    check, _, gateway, quote = _setup()
    _pay(gateway, quote)
    await check.execute(quote.id)
    again = await check.execute(quote.id)
    assert again.status is PaymentCheckStatus.ALREADY_APPROVED and again.found


async def test_without_payments_it_is_not_found_and_the_quote_still_open() -> None:
    check, _, gateway, quote = _setup()
    _pay(gateway, quote, status="rejected", date_approved=None)
    result = await check.execute(quote.id)
    assert result == PaymentCheckResult(PaymentCheckStatus.NOT_FOUND, quote_expired=False)
    assert not result.found


@pytest.mark.parametrize(
    "quote",
    [
        make_quote(status=QuoteStatus.EXPIRED),
        make_quote(status=QuoteStatus.CANCELLED),
        make_quote(expires_at=NOW - timedelta(minutes=1)),
    ],
)
async def test_without_payment_an_expired_quote_must_be_renewed(quote: Quote) -> None:
    check, *_ = _setup(quote)
    assert (await check.execute(quote.id)).quote_expired is True


async def test_a_payment_within_the_link_is_accepted_even_if_the_quote_expired_meanwhile() -> None:
    """4.8: el pago se detecta tarde, pero se aprobó dentro de la vigencia del link."""

    quote = make_quote(expires_at=NOW - timedelta(minutes=1))
    check, uow, gateway, _ = _setup(quote)
    uow.state.links[quote.id] = make_link(quote, expires_at=NOW + timedelta(hours=1))
    _pay(gateway, quote, date_approved=NOW - timedelta(minutes=2))

    assert (await check.execute(quote.id)).status is PaymentCheckStatus.APPROVED


async def test_a_quote_converted_by_another_payment_is_not_expired() -> None:
    check, *_ = _setup(make_quote(status=QuoteStatus.CONVERTED))
    result = await check.execute(make_quote().id)
    assert result.quote_expired is True  # cotización desconocida
    check, _, _, quote = _setup(make_quote(status=QuoteStatus.CONVERTED))
    assert (await check.execute(quote.id)).quote_expired is False


async def test_a_payment_without_capacity_is_confirming() -> None:
    check, uow, gateway, quote = _setup()
    uow.state.availability[quote.id] = AvailabilityStatus.CONFLICT
    _pay(gateway, quote)
    assert (await check.execute(quote.id)).status is PaymentCheckStatus.CONFIRMING
    # Repetido, el pago ya registrado en revisión sigue informándose igual.
    assert (await check.execute(quote.id)).status is PaymentCheckStatus.CONFIRMING


async def test_two_payments_report_the_approved_one_over_the_duplicate() -> None:
    check, uow, gateway, quote = _setup()
    _pay(gateway, quote)
    _pay(gateway, quote)

    assert (await check.execute(quote.id)).status is PaymentCheckStatus.APPROVED
    statuses = sorted(p.validation_status.value for p in uow.state.payments.values())
    assert statuses == ["REFUND_PENDING", "VERIFIED"]


async def test_a_lone_duplicate_is_reported() -> None:
    check, uow, gateway, quote = _setup()
    _pay(gateway, quote)
    await check.execute(quote.id)
    gateway.payments.clear()
    _pay(gateway, quote, mp_payment_id="555")
    assert (await check.execute(quote.id)).status is PaymentCheckStatus.DUPLICATE
    assert (await check.execute(quote.id)).status is PaymentCheckStatus.DUPLICATE


@pytest.mark.parametrize(
    "error", [PaymentGatewayUnavailableError("500"), PaymentGatewayRejectedError("400")]
)
async def test_mercado_pago_failures_are_unavailable(error: Exception) -> None:
    check, _, gateway, quote = _setup()
    gateway.fail_with = error
    result = await check.execute(quote.id)
    assert result.status is PaymentCheckStatus.UNAVAILABLE and not result.found


async def test_a_failure_while_processing_is_unavailable() -> None:
    check, _, gateway, quote = _setup()
    _pay(gateway, quote)
    original = gateway.get_payment

    async def failing(mp_payment_id: str):  # type: ignore[no-untyped-def]
        raise PaymentGatewayUnavailableError("500")

    gateway.get_payment = failing  # type: ignore[method-assign]
    assert (await check.execute(quote.id)).status is PaymentCheckStatus.UNAVAILABLE
    gateway.get_payment = original  # type: ignore[method-assign]


async def test_without_gateway_the_check_says_it_is_disabled() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quote = uow.add_quote(make_quote())
    check = CheckMercadoPagoPayment(
        None, ProcessMercadoPagoPayment(None, uow, FixedClock()), uow, FixedClock()
    )
    assert await check.execute(quote.id) == PaymentCheckResult(PaymentCheckStatus.GATEWAY_DISABLED)


async def test_wrong_amount_is_confirming_not_approved() -> None:
    check, _, gateway, quote = _setup()
    _pay(gateway, quote, amount=Decimal("1.00"))
    assert (await check.execute(quote.id)).status is PaymentCheckStatus.CONFIRMING


async def test_links_voided_by_this_payment_are_notified() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quote = uow.add_quote(make_quote())
    uow.state.links[quote.id] = make_link(quote)
    rival = uow.add_quote(make_quote(event_date=quote.event_date, event_time=quote.event_time))
    uow.state.links[rival.id] = make_link(rival)
    uow.state.availability[rival.id] = AvailabilityStatus.CONFLICT
    gateway, clock = FakePaymentGatewayAdapter(), FixedClock()
    process = ProcessMercadoPagoPayment(
        gateway, uow, clock, VoidConflictingPaymentLinks(uow, gateway, clock)
    )
    notifier = AsyncMock()
    check = CheckMercadoPagoPayment(gateway, process, uow, clock, notifier=notifier)
    _pay(gateway, quote)

    assert (await check.execute(quote.id)).status is PaymentCheckStatus.APPROVED
    notifier.notify_voided_links.assert_awaited_once_with((rival.id,))
    notifier.notify_outcome.assert_not_awaited()
