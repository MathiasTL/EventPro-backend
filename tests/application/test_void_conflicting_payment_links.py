"""VoidConflictingPaymentLinks: anula los links que el evento nuevo deja en CONFLICT (4.4)."""

from datetime import date, timedelta

from structlog.testing import capture_logs

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.payment_gateway_dto import PaymentPreferenceRequest
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.domain.entities.payment_link import PaymentLinkStatus
from app.domain.entities.quote import Quote, QuoteStatus
from app.domain.exceptions.payment_gateway_exceptions import PaymentGatewayUnavailableError
from app.domain.value_objects.money import Money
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

DAY = date(2026, 12, 20)


async def _rival(
    uow: InMemoryMercadoPagoUnitOfWork,
    gateway: FakePaymentGatewayAdapter,
    availability: AvailabilityStatus,
    **quote_changes: object,
) -> Quote:
    quote = uow.add_quote(make_quote(**{"event_date": DAY, **quote_changes}))  # type: ignore[arg-type]
    preference = await gateway.create_preference(
        PaymentPreferenceRequest(quote.id, Money(ADVANCE), "Adelanto", NOW + timedelta(hours=2))
    )
    uow.state.links[quote.id] = make_link(quote, preference_id=preference.preference_id)
    uow.state.availability[quote.id] = availability
    return quote


def _setup() -> tuple[
    VoidConflictingPaymentLinks, InMemoryMercadoPagoUnitOfWork, FakePaymentGatewayAdapter, Quote
]:
    uow = InMemoryMercadoPagoUnitOfWork()
    converted = uow.add_quote(make_quote(status=QuoteStatus.CONVERTED, event_date=DAY))
    uow.state.links[converted.id] = make_link(converted)
    gateway = FakePaymentGatewayAdapter()
    return VoidConflictingPaymentLinks(uow, gateway, FixedClock()), uow, gateway, converted


async def test_conflicting_links_are_voided_and_their_preference_expired() -> None:
    use_case, uow, gateway, converted = _setup()
    conflict = await _rival(uow, gateway, AvailabilityStatus.CONFLICT)
    overbooked = await _rival(uow, gateway, AvailabilityStatus.REQUIRES_MANUAL_APPROVAL)
    free = await _rival(uow, gateway, AvailabilityStatus.AVAILABLE)
    next_day = await _rival(
        uow, gateway, AvailabilityStatus.CONFLICT, event_date=DAY + timedelta(days=1)
    )
    far = await _rival(
        uow, gateway, AvailabilityStatus.CONFLICT, event_date=DAY + timedelta(days=3)
    )

    voided = await use_case.execute(converted.id)

    assert set(voided) == {conflict.id, next_day.id}
    links = uow.state.links
    assert links[conflict.id].status is PaymentLinkStatus.VOIDED
    assert links[conflict.id].voided_at == NOW
    for kept in (overbooked, free, far, converted):
        assert links[kept.id].status is PaymentLinkStatus.ACTIVE
    expired = gateway.preferences[links[conflict.id].preference_id]
    assert expired.expires_at == NOW
    assert gateway.preferences[links[overbooked.id].preference_id].expires_at > NOW


async def test_quotes_no_longer_waiting_for_payment_are_skipped() -> None:
    use_case, uow, gateway, converted = _setup()
    cancelled = await _rival(uow, gateway, AvailabilityStatus.CONFLICT)
    uow.state.quotes[cancelled.id].cancel()
    assert await use_case.execute(converted.id) == ()
    assert uow.state.links[cancelled.id].status is PaymentLinkStatus.ACTIVE


async def test_expired_links_and_missing_packages_are_skipped() -> None:
    use_case, uow, gateway, converted = _setup()
    rival = await _rival(uow, gateway, AvailabilityStatus.CONFLICT)
    uow.catalog.get_package.return_value = None
    assert await use_case.execute(converted.id) == ()
    uow.state.links[rival.id] = make_link(rival, expires_at=NOW)
    assert await use_case.execute(converted.id) == ()


async def test_mercado_pago_failure_does_not_revert_the_voiding() -> None:
    use_case, uow, gateway, converted = _setup()
    rival = await _rival(uow, gateway, AvailabilityStatus.CONFLICT)
    gateway.fail_with = PaymentGatewayUnavailableError("500")

    with capture_logs() as logs:
        voided = await use_case.execute(converted.id)

    assert voided == (rival.id,)
    assert uow.state.links[rival.id].status is PaymentLinkStatus.VOIDED
    assert any(entry["event"] == "payment_link_expire_failed" for entry in logs)


async def test_without_gateway_the_link_is_still_voided() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    converted = uow.add_quote(make_quote(status=QuoteStatus.CONVERTED, event_date=DAY))
    rival = await _rival(uow, FakePaymentGatewayAdapter(), AvailabilityStatus.CONFLICT)
    use_case = VoidConflictingPaymentLinks(uow, None, FixedClock())
    assert await use_case.execute(converted.id) == (rival.id,)


async def test_unknown_quote_and_errors_never_escape() -> None:
    use_case, uow, gateway, converted = _setup()
    assert await use_case.execute(make_quote().id) == ()
    await _rival(uow, gateway, AvailabilityStatus.CONFLICT)
    uow.catalog.get_package.side_effect = RuntimeError("db")

    with capture_logs() as logs:
        assert await use_case.execute(converted.id) == ()

    assert logs[0]["event"] == "payment_links_void_failed"
    assert logs[0]["error_type"] == "RuntimeError"
