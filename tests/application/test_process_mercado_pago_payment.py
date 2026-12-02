"""ProcessMercadoPagoPayment con dobles en memoria (spec 10, 4.1, 4.8 y 4.9)."""

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.payment_gateway_dto import GatewayPayment, PaymentPreferenceRequest
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.entities.payment_link import PaymentLinkStatus
from app.domain.entities.quote import Quote, QuoteStatus
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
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


def _setup(
    quote: Quote | None = None, *, with_link: bool = True, void: bool = True
) -> tuple[
    ProcessMercadoPagoPayment, InMemoryMercadoPagoUnitOfWork, FakePaymentGatewayAdapter, Quote
]:
    quote = quote or make_quote()
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=make_link(quote) if with_link else None)
    gateway = FakePaymentGatewayAdapter()
    clock = FixedClock()
    voider = VoidConflictingPaymentLinks(uow, gateway, clock) if void else None
    return ProcessMercadoPagoPayment(gateway, uow, clock, voider), uow, gateway, quote


def _approved(
    gateway: FakePaymentGatewayAdapter, quote: Quote, **changes: object
) -> GatewayPayment:
    values: dict = {
        "quote_id": quote.id,
        "amount": ADVANCE,
        "date_approved": NOW - timedelta(minutes=1),
    }
    values.update(changes)
    return gateway.add_payment(**values)


def _only_payment(uow: InMemoryMercadoPagoUnitOfWork) -> Payment:
    (payment,) = uow.state.payments.values()
    return payment


# --- Camino feliz --------------------------------------------------------------------------


async def test_approved_payment_is_verified_by_the_system_and_creates_the_event() -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote)

    outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.VERIFIED
    assert not outcome.retryable
    payment = _only_payment(uow)
    assert payment.payment_method is PaymentMethod.MERCADO_PAGO
    assert payment.validation_status is PaymentValidationStatus.VERIFIED
    assert payment.verified_by_user_id is None and payment.verified_at == NOW
    assert payment.mp_payment_id == remote.mp_payment_id
    assert payment.event_id == outcome.event_id == uow.state.events[quote.id]
    assert uow.state.quotes[quote.id].status is QuoteStatus.CONVERTED
    uow.contracts.prepare_payment_event.assert_awaited_once_with(outcome.event_id, quote.id)
    uow.contracts.issue_for_event.assert_awaited_once_with(outcome.event_id, None)
    assert outcome.contract_issued
    entry = uow.audit_port.record.await_args.args[0]
    assert entry.action == "MP_PAYMENT_VERIFIED" and entry.user_id is None
    assert entry.entity_id == payment.id
    assert entry.new_values["mp_payment_id"] == remote.mp_payment_id


# --- Entradas que no registran nada ----------------------------------------------------------


async def test_without_gateway_nothing_happens() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    use_case = ProcessMercadoPagoPayment(None, uow, FixedClock())
    outcome = await use_case.execute("123")
    assert outcome.status is ProcessStatus.GATEWAY_DISABLED
    assert uow.state.commits == 0


async def test_mercado_pago_down_is_retryable_and_records_nothing() -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote)
    gateway.fail_with = PaymentGatewayUnavailableError("500")

    with capture_logs() as logs:
        outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.GATEWAY_UNAVAILABLE and outcome.retryable
    assert uow.state.payments == {} and uow.state.commits == 0
    assert logs[0]["event"] == "mercado_pago_payment_lookup_failed"


async def test_rejected_lookup_and_unknown_payment_are_not_found() -> None:
    use_case, uow, gateway, _ = _setup()
    assert (await use_case.execute("999")).status is ProcessStatus.NOT_FOUND
    gateway.fail_with = PaymentGatewayRejectedError("bad id")
    assert (await use_case.execute("abc")).status is ProcessStatus.NOT_FOUND
    assert uow.state.payments == {}


@pytest.mark.parametrize("status", ["pending", "rejected", "in_process", "cancelled"])
async def test_payments_that_are_not_approved_are_ignored(status: str) -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote, status=status, date_approved=None)
    outcome = await use_case.execute(remote.mp_payment_id)
    assert outcome.status is ProcessStatus.NOT_APPROVED
    assert uow.state.payments == {}


@pytest.mark.parametrize("reference", [None, "no-es-un-uuid", str(uuid4())])
async def test_unknown_references_record_nothing(reference: str | None) -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote)
    gateway.payments[remote.mp_payment_id] = replace(remote, external_reference=reference)
    outcome = await use_case.execute(remote.mp_payment_id)
    assert outcome.status is ProcessStatus.UNKNOWN_REFERENCE
    assert uow.state.payments == {}


# --- Discrepancias -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"amount": Decimal("9.99")}, ManualReviewReason.MISMATCH),
        ({"amount": Decimal("100.00")}, ManualReviewReason.MISMATCH),
        ({"amount": Decimal("10.001")}, ManualReviewReason.MISMATCH),
        ({"date_approved": None}, ManualReviewReason.MISMATCH),
        ({"date_approved": NOW + timedelta(hours=2, seconds=1)}, ManualReviewReason.LATE_APPROVAL),
    ],
)
async def test_discrepancies_go_to_manual_review_without_event(
    changes: dict, reason: ManualReviewReason
) -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote, **changes)

    outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.MANUAL_REVIEW
    assert outcome.review_reason is reason
    payment = _only_payment(uow)
    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    assert payment.manual_review_reason is reason and payment.event_id is None
    assert uow.state.events == {}
    assert uow.state.quotes[quote.id].status is QuoteStatus.PAYMENT_STARTED
    uow.contracts.issue_for_event.assert_not_awaited()
    uow.audit_port.record.assert_not_awaited()


@pytest.mark.parametrize(
    "changes", [{"currency": "USD"}, {"amount": Decimal("0")}, {"amount": Decimal("-10")}]
)
async def test_payments_that_cannot_be_an_advance_are_reported_but_not_recorded(
    changes: dict,
) -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote, **changes)

    with capture_logs() as logs:
        outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.MANUAL_REVIEW
    assert outcome.review_reason is ManualReviewReason.MISMATCH
    assert outcome.quote_id == quote.id and outcome.payment_id is None
    assert uow.state.payments == {} and uow.state.events == {}
    assert logs[0]["event"] == "mercado_pago_payment_unrecordable"
    assert logs[0]["log_level"] == "error"


async def test_a_quote_without_link_is_a_mismatch() -> None:
    use_case, uow, gateway, quote = _setup(with_link=False)
    remote = _approved(gateway, quote)
    outcome = await use_case.execute(remote.mp_payment_id)
    assert outcome.review_reason is ManualReviewReason.MISMATCH


async def test_payment_made_in_time_on_a_voided_link_is_still_evaluated() -> None:
    use_case, uow, gateway, quote = _setup()
    uow.state.links[quote.id].void(NOW - timedelta(minutes=5))
    remote = _approved(gateway, quote)
    outcome = await use_case.execute(remote.mp_payment_id)
    assert outcome.status is ProcessStatus.VERIFIED


# --- Estados de la cotización y del adelanto -------------------------------------------------


async def test_payment_after_a_verified_advance_is_a_duplicate_to_refund() -> None:
    use_case, uow, gateway, quote = _setup()
    first = _approved(gateway, quote)
    assert (await use_case.execute(first.mp_payment_id)).status is ProcessStatus.VERIFIED
    second = _approved(gateway, quote)

    outcome = await use_case.execute(second.mp_payment_id)

    assert outcome.status is ProcessStatus.DUPLICATE
    duplicate = next(p for p in uow.state.payments.values() if p.id == outcome.payment_id)
    assert duplicate.validation_status is PaymentValidationStatus.REFUND_PENDING
    assert duplicate.manual_review_reason is ManualReviewReason.DUPLICATE
    assert duplicate.event_id is None
    assert len(uow.state.events) == 1
    assert uow.contracts.issue_for_event.await_count == 1


async def test_verified_yape_advance_makes_the_link_payment_a_duplicate() -> None:
    use_case, uow, gateway, quote = _setup()
    yape = Payment(
        quote_id=quote.id,
        event_id=uuid4(),
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(ADVANCE),
        evidence_path="evidence/yape.png",
        validation_status=PaymentValidationStatus.VERIFIED,
        verified_by_user_id=uuid4(),
        verified_at=NOW,
    )
    uow.state.payments[yape.id] = yape
    remote = _approved(gateway, quote)
    assert (await use_case.execute(remote.mp_payment_id)).status is ProcessStatus.DUPLICATE


async def test_converted_quote_makes_it_a_duplicate() -> None:
    use_case, _, gateway, quote = _setup(make_quote(status=QuoteStatus.CONVERTED))
    remote = _approved(gateway, quote)
    assert (await use_case.execute(remote.mp_payment_id)).status is ProcessStatus.DUPLICATE


@pytest.mark.parametrize(
    ("status", "reason"),
    [
        (QuoteStatus.EXPIRED, ManualReviewReason.LATE_APPROVAL),
        (QuoteStatus.CANCELLED, ManualReviewReason.MISMATCH),
        (QuoteStatus.SENT, ManualReviewReason.MISMATCH),
    ],
)
async def test_quotes_not_waiting_for_payment_are_not_converted(
    status: QuoteStatus, reason: ManualReviewReason
) -> None:
    use_case, uow, gateway, quote = _setup(make_quote(status=status))
    remote = _approved(gateway, quote)

    outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.MANUAL_REVIEW and outcome.review_reason is reason
    assert uow.state.quotes[quote.id].status is status
    assert uow.state.events == {}


@pytest.mark.parametrize(
    ("availability", "reason"),
    [
        (AvailabilityStatus.REQUIRES_MANUAL_APPROVAL, ManualReviewReason.OVERBOOKED),
        (AvailabilityStatus.CONFLICT, ManualReviewReason.CONFLICT),
    ],
)
async def test_without_capacity_the_payment_waits_for_the_manager(
    availability: AvailabilityStatus, reason: ManualReviewReason
) -> None:
    use_case, uow, gateway, quote = _setup()
    uow.state.availability[quote.id] = availability
    remote = _approved(gateway, quote)

    outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.MANUAL_REVIEW and outcome.review_reason is reason
    assert _only_payment(uow).manual_review_reason is reason
    assert uow.state.events == {}
    assert uow.state.quotes[quote.id].status is QuoteStatus.PAYMENT_STARTED


# --- Idempotencia y efectos después del commit ---------------------------------------------


async def test_the_same_payment_twice_is_processed_once() -> None:
    use_case, uow, gateway, quote = _setup()
    remote = _approved(gateway, quote)

    first = await use_case.execute(remote.mp_payment_id)
    again = await use_case.execute(remote.mp_payment_id)

    assert first.status is ProcessStatus.VERIFIED
    assert again.status is ProcessStatus.ALREADY_PROCESSED
    assert again.payment_id == first.payment_id
    assert again.payment_status is PaymentValidationStatus.VERIFIED
    assert len(uow.state.payments) == 1 and len(uow.state.events) == 1
    assert uow.contracts.issue_for_event.await_count == 1


async def test_contract_failure_after_commit_keeps_the_payment_verified() -> None:
    use_case, uow, gateway, quote = _setup()
    uow.contracts.issue_for_event.side_effect = RuntimeError("pdf roto")
    remote = _approved(gateway, quote)

    with capture_logs() as logs:
        outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.status is ProcessStatus.VERIFIED and not outcome.contract_issued
    assert _only_payment(uow).validation_status is PaymentValidationStatus.VERIFIED
    failure = next(e for e in logs if e["event"] == "mercado_pago_contract_failed")
    assert failure["log_level"] == "error" and failure["error_type"] == "RuntimeError"


async def test_conflicting_links_are_voided_after_the_conversion() -> None:
    use_case, uow, gateway, quote = _setup()
    rival = uow.add_quote(make_quote(event_date=quote.event_date, event_time=quote.event_time))
    rival_preference = await gateway.create_preference(
        PaymentPreferenceRequest(
            quote_id=rival.id,
            amount=Money(ADVANCE),
            description="Adelanto",
            expires_at=NOW + timedelta(hours=2),
        )
    )
    uow.state.links[rival.id] = make_link(rival, preference_id=rival_preference.preference_id)
    uow.state.availability[rival.id] = AvailabilityStatus.CONFLICT
    remote = _approved(gateway, quote)

    outcome = await use_case.execute(remote.mp_payment_id)

    assert outcome.voided_quote_ids == (rival.id,)
    assert uow.state.links[rival.id].status is PaymentLinkStatus.VOIDED
    assert gateway.preferences[rival_preference.preference_id].expires_at == NOW
    assert uow.state.links[quote.id].status is PaymentLinkStatus.ACTIVE
