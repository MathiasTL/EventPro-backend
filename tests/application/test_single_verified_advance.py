"""Un solo adelanto VERIFIED por cotización en cada ruta que verifica o aprueba (PR #64).

Rutas: VerifyPayment (con y sin ``event_id``), ApproveOverbooked (sobrecupo, conflicto con
``resolution_note`` y ``event_id`` explícito) y ProcessMercadoPagoPayment, incluida la carrera en
la que el índice único rechaza el pago de Mercado Pago y se reintenta como duplicado. La
confirmación manual se prueba en ``tests/integration/test_single_verified_advance.py``.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from structlog.testing import capture_logs

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.override_dto import ApproveOverbookedInput, OverbookedDecision
from app.application.dtos.payment_dto import VerifyPaymentInput
from app.application.services.audit_service import AuditService
from app.application.use_cases.payment.approve_overbooked_payment import (
    ApproveOverbookedPaymentUseCase,
)
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.verify_payment import VerifyPaymentUseCase
from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.entities.quote import Quote
from app.domain.exceptions.payment_exceptions import (
    AdvanceAlreadyVerifiedError,
    InvalidPaymentStateError,
)
from app.domain.exceptions.resource_exceptions import ValidationError
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from tests.mercado_pago_support import (
    ADVANCE,
    NOW,
    FakeQuoteEvents,
    FixedClock,
    InMemoryMercadoPagoUnitOfWork,
    InMemoryState,
    _Payments,
    make_link,
    make_quote,
)


def _advance(
    quote_id: UUID,
    status: PaymentValidationStatus = PaymentValidationStatus.PENDING_VERIFICATION,
    reason: ManualReviewReason | None = None,
) -> Payment:
    payment = Payment(
        quote_id=quote_id,
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(Decimal("10.00")),
        evidence_path="uploads/advance.jpg",
    )
    if status is PaymentValidationStatus.VERIFIED:
        payment.verify(verified_by_user_id=uuid4(), event_id=uuid4(), verified_at=datetime.now(UTC))
    elif status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL:
        payment.require_manual_approval(reason)
    return payment


def _payments(payment: Payment, verified: Payment | None) -> AsyncMock:
    payments = AsyncMock()
    payments.get_by_id.return_value = payment
    payments.find_verified_advance.return_value = verified
    return payments


# --- VerifyPayment -----------------------------------------------------------------------------


def _verify_use_case(
    payment: Payment, verified: Payment | None
) -> tuple[VerifyPaymentUseCase, AsyncMock, AsyncMock, FakeQuoteEvents]:
    state = InMemoryState()
    quote = make_quote()
    state.quotes[payment.quote_id] = quote
    state.availability[payment.quote_id] = AvailabilityStatus.AVAILABLE
    payments = _payments(payment, verified)
    contracts = AsyncMock()
    events = FakeQuoteEvents(state)
    return VerifyPaymentUseCase(payments, contracts, events), payments, contracts, events


@pytest.mark.parametrize("explicit_event", [False, True])
async def test_verify_fails_when_another_advance_is_verified(explicit_event: bool) -> None:
    quote_id = uuid4()
    payment = _advance(quote_id)
    use_case, payments, contracts, _ = _verify_use_case(
        payment, _advance(quote_id, PaymentValidationStatus.VERIFIED)
    )

    with pytest.raises(AdvanceAlreadyVerifiedError, match="duplicado"):
        await use_case.execute(
            VerifyPaymentInput(
                payment_id=payment.id,
                action="VERIFIED",
                verified_by_user_id=uuid4(),
                event_id=uuid4() if explicit_event else None,
            )
        )

    assert payment.validation_status is PaymentValidationStatus.PENDING_VERIFICATION
    payments.save.assert_not_awaited()
    contracts.prepare_payment_event.assert_not_awaited()
    contracts.issue_for_event.assert_not_awaited()


async def test_verify_without_contracts_also_checks_the_rule() -> None:
    quote_id = uuid4()
    payment = _advance(quote_id)
    payments = _payments(payment, _advance(quote_id, PaymentValidationStatus.VERIFIED))

    with pytest.raises(AdvanceAlreadyVerifiedError):
        await VerifyPaymentUseCase(payments).execute(
            VerifyPaymentInput(
                payment_id=payment.id,
                action="VERIFIED",
                verified_by_user_id=uuid4(),
                event_id=uuid4(),
            )
        )


async def test_verify_succeeds_when_the_verified_advance_is_itself() -> None:
    """Sin otro adelanto verificado (o si el único es este mismo pago) la regla no bloquea."""

    payment = _advance(uuid4())
    use_case, payments, _, _ = _verify_use_case(payment, None)

    result = await use_case.execute(
        VerifyPaymentInput(payment_id=payment.id, action="VERIFIED", verified_by_user_id=uuid4())
    )

    assert result.validation_status is PaymentValidationStatus.VERIFIED
    payments.save.assert_awaited_once()


async def test_duplicate_action_sends_the_leftover_advance_to_refund_pending() -> None:
    quote_id = uuid4()
    payment = _advance(quote_id)
    use_case, payments, contracts, _ = _verify_use_case(
        payment, _advance(quote_id, PaymentValidationStatus.VERIFIED)
    )
    manager = uuid4()

    result = await use_case.execute(
        VerifyPaymentInput(payment_id=payment.id, action="duplicate", verified_by_user_id=manager)
    )

    assert result.validation_status is PaymentValidationStatus.REFUND_PENDING
    assert result.event_id is None
    assert payment.manual_review_reason is ManualReviewReason.DUPLICATE
    assert payment.verified_by_user_id == manager
    payments.save.assert_awaited_once_with(payment)
    contracts.issue_for_event.assert_not_awaited()


@pytest.mark.parametrize("only_itself", [False, True])
async def test_duplicate_action_needs_another_verified_advance(only_itself: bool) -> None:
    payment = _advance(uuid4())
    use_case, payments, _, _ = _verify_use_case(payment, payment if only_itself else None)

    with pytest.raises(InvalidPaymentStateError, match="no es un duplicado"):
        await use_case.execute(
            VerifyPaymentInput(
                payment_id=payment.id, action="DUPLICATE", verified_by_user_id=uuid4()
            )
        )

    payments.save.assert_not_awaited()


async def test_unknown_action_lists_duplicate() -> None:
    payment = _advance(uuid4())
    use_case, *_ = _verify_use_case(payment, None)
    with pytest.raises(ValidationError, match="DUPLICATE"):
        await use_case.execute(
            VerifyPaymentInput(payment_id=payment.id, action="OTRA", verified_by_user_id=uuid4())
        )


# --- ApproveOverbooked -------------------------------------------------------------------------


def _approve_use_case(
    payment: Payment, verified: Payment | None, availability: AvailabilityStatus
) -> tuple[ApproveOverbookedPaymentUseCase, AsyncMock, AsyncMock, AsyncMock]:
    state = InMemoryState()
    state.quotes[payment.quote_id] = make_quote()
    state.availability[payment.quote_id] = availability
    payments = _payments(payment, verified)
    audit_port = AsyncMock()
    contracts = AsyncMock()
    use_case = ApproveOverbookedPaymentUseCase(
        payments, AuditService(audit_port), AsyncMock(), contracts, FakeQuoteEvents(state)
    )
    return use_case, payments, audit_port, contracts


@pytest.mark.parametrize(
    ("reason", "availability", "extra"),
    [
        pytest.param(
            ManualReviewReason.OVERBOOKED,
            AvailabilityStatus.REQUIRES_MANUAL_APPROVAL,
            {},
            id="sobrecupo",
        ),
        pytest.param(
            ManualReviewReason.CONFLICT,
            AvailabilityStatus.CONFLICT,
            {"resolution_note": "Se acordó otro horario"},
            id="conflicto-con-nota",
        ),
        pytest.param(
            ManualReviewReason.MISMATCH, AvailabilityStatus.AVAILABLE, {}, id="discrepancia"
        ),
        pytest.param(None, AvailabilityStatus.AVAILABLE, {"event_id": uuid4()}, id="event-id"),
    ],
)
async def test_approve_fails_when_another_advance_is_verified(
    reason: ManualReviewReason | None,
    availability: AvailabilityStatus,
    extra: dict[str, Any],
) -> None:
    quote_id = uuid4()
    payment = _advance(quote_id, PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL, reason)
    use_case, payments, audit_port, contracts = _approve_use_case(
        payment, _advance(quote_id, PaymentValidationStatus.VERIFIED), availability
    )

    with pytest.raises(AdvanceAlreadyVerifiedError):
        await use_case.execute(
            ApproveOverbookedInput(
                payment_id=payment.id,
                decision=OverbookedDecision.APPROVE,
                decided_by_user_id=uuid4(),
                notes="Revisado",
                **extra,
            )
        )

    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    payments.save.assert_not_awaited()
    contracts.prepare_payment_event.assert_not_awaited()
    audit_port.record.assert_not_awaited()


async def test_reject_still_works_when_another_advance_is_verified() -> None:
    """El adelanto que sobra en aprobación manual se rechaza a REFUND_PENDING, como siempre."""

    quote_id = uuid4()
    payment = _advance(
        quote_id, PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL, ManualReviewReason.OVERBOOKED
    )
    use_case, payments, _, _ = _approve_use_case(
        payment,
        _advance(quote_id, PaymentValidationStatus.VERIFIED),
        AvailabilityStatus.REQUIRES_MANUAL_APPROVAL,
    )

    result = await use_case.execute(
        ApproveOverbookedInput(
            payment_id=payment.id,
            decision=OverbookedDecision.REJECT,
            decided_by_user_id=uuid4(),
            notes="Ya pagó con el link",
        )
    )

    assert result.validation_status is PaymentValidationStatus.REFUND_PENDING
    payments.save.assert_awaited_once()


# --- ProcessMercadoPagoPayment -----------------------------------------------------------------


def _mercado_pago() -> tuple[
    ProcessMercadoPagoPayment, InMemoryMercadoPagoUnitOfWork, FakePaymentGatewayAdapter, Quote
]:
    quote = make_quote()
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=make_link(quote))
    gateway = FakePaymentGatewayAdapter()
    return ProcessMercadoPagoPayment(gateway, uow, FixedClock()), uow, gateway, quote


def _approved(gateway: FakePaymentGatewayAdapter, quote: Quote) -> str:
    remote = gateway.add_payment(
        quote_id=quote.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=1)
    )
    return remote.mp_payment_id


def _verified(uow: InMemoryMercadoPagoUnitOfWork) -> list[Payment]:
    return [
        payment
        for payment in uow.state.payments.values()
        if payment.validation_status is PaymentValidationStatus.VERIFIED
    ]


async def test_mercado_pago_payment_is_a_duplicate_when_an_advance_is_verified() -> None:
    use_case, uow, gateway, quote = _mercado_pago()
    yape = _advance(quote.id, PaymentValidationStatus.VERIFIED)
    uow.state.payments[yape.id] = yape

    outcome = await use_case.execute(_approved(gateway, quote))

    assert outcome.status is ProcessStatus.DUPLICATE
    assert [payment.id for payment in _verified(uow)] == [yape.id]


async def test_mercado_pago_retries_as_duplicate_after_losing_the_race(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Un encargado verificó otro adelanto sin el candado: el índice único rechaza este pago."""

    use_case, uow, gateway, quote = _mercado_pago()
    winner = _advance(quote.id, PaymentValidationStatus.VERIFIED)
    save = _Payments.save

    async def save_losing_once(self: _Payments, payment: Payment) -> Payment:
        if (
            payment.is_mercado_pago
            and payment.validation_status is PaymentValidationStatus.VERIFIED
        ):
            # La verificación del encargado confirmó primero; la base rechaza la segunda.
            uow.state.payments[winner.id] = winner
            raise AdvanceAlreadyVerifiedError()
        return await save(self, payment)

    monkeypatch.setattr(_Payments, "save", save_losing_once)

    with capture_logs() as logs:
        outcome = await use_case.execute(_approved(gateway, quote))

    assert outcome.status is ProcessStatus.DUPLICATE
    assert [payment.id for payment in _verified(uow)] == [winner.id]
    mp_payment = next(p for p in uow.state.payments.values() if p.is_mercado_pago)
    assert mp_payment.validation_status is PaymentValidationStatus.REFUND_PENDING
    assert mp_payment.manual_review_reason is ManualReviewReason.DUPLICATE
    assert any(log["event"] == "mercado_pago_payment_lost_verification_race" for log in logs)
