"""Decisión C6 (spec 10) y regresión de VerifyPayment y ApproveOverbooked.

Aprobar un adelanto en ``CONFLICT`` revalida el cupo; si sigue en conflicto se rechaza salvo que
venga ``resolution_note``, que queda en la auditoría. El sobrecupo se aprueba como siempre.
"""

from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.override_dto import (
    ApproveOverbookedDTO,
    ApproveOverbookedInput,
    OverbookedDecision,
)
from app.application.dtos.payment_dto import VerifyPaymentInput
from app.application.ports.output.quote_event_port import ANY_AVAILABILITY
from app.application.services.audit_service import AuditService
from app.application.use_cases.payment.approve_overbooked_payment import (
    ApproveOverbookedPaymentUseCase,
)
from app.application.use_cases.payment.verify_payment import VerifyPaymentUseCase
from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.exceptions.payment_exceptions import SlotStillInConflictError
from app.domain.value_objects.money import Money
from tests.mercado_pago_support import FakeQuoteEvents, InMemoryState, make_quote


def _payment(
    status: PaymentValidationStatus, reason: ManualReviewReason | None, quote_id: UUID
) -> Payment:
    return Payment(
        quote_id=quote_id,
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(Decimal("10.00")),
        evidence_path="uploads/advance.jpg",
        validation_status=status,
        manual_review_reason=reason,
    )


def _approval(
    reason: ManualReviewReason | None, availability: AvailabilityStatus
) -> tuple[ApproveOverbookedPaymentUseCase, Payment, FakeQuoteEvents, AsyncMock, AsyncMock]:
    state = InMemoryState()
    quote = make_quote()
    state.quotes[quote.id] = quote
    state.availability[quote.id] = availability
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL, reason, quote.id)
    payments = AsyncMock()
    payments.get_by_id.return_value = payment
    payments.find_verified_advance.return_value = None
    audit_port = AsyncMock()
    contracts = AsyncMock()
    events = FakeQuoteEvents(state)
    use_case = ApproveOverbookedPaymentUseCase(
        payments, AuditService(audit_port), AsyncMock(), contracts, events
    )
    return use_case, payment, events, audit_port, contracts


async def _approve(
    use_case: ApproveOverbookedPaymentUseCase, payment: Payment, **extra: Any
) -> ApproveOverbookedDTO:
    return await use_case.execute(
        ApproveOverbookedInput(
            payment_id=payment.id,
            decision=OverbookedDecision.APPROVE,
            decided_by_user_id=uuid4(),
            notes="Revisado",
            **extra,
        )
    )


async def test_conflict_that_persists_is_rejected_without_a_note() -> None:
    use_case, payment, events, audit_port, contracts = _approval(
        ManualReviewReason.CONFLICT, AvailabilityStatus.CONFLICT
    )

    with pytest.raises(SlotStillInConflictError, match="resolution_note"):
        await _approve(use_case, payment)

    assert events.calls[0]["check_availability"] is True
    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    contracts.issue_for_event.assert_not_awaited()
    audit_port.record.assert_not_awaited()


@pytest.mark.parametrize("note", [None, "", "   "])
async def test_a_blank_note_does_not_count(note: str | None) -> None:
    use_case, payment, *_ = _approval(ManualReviewReason.CONFLICT, AvailabilityStatus.CONFLICT)
    with pytest.raises(SlotStillInConflictError):
        await _approve(use_case, payment, resolution_note=note)


async def test_conflict_with_a_resolution_note_is_approved_and_audited() -> None:
    use_case, payment, events, audit_port, contracts = _approval(
        ManualReviewReason.CONFLICT, AvailabilityStatus.CONFLICT
    )

    result = await _approve(
        use_case, payment, resolution_note="  Se movió el show a las 18:00 con el cliente.  "
    )

    assert result.validation_status is PaymentValidationStatus.VERIFIED
    assert events.calls[0]["accept"] == ANY_AVAILABILITY
    contracts.issue_for_event.assert_awaited_once()
    entry = audit_port.record.await_args.args[0]
    assert entry.action == "APPROVE_OVERBOOKED_PAYMENT"
    assert entry.new_values == {
        "validation_status": "VERIFIED",
        "notes": "Revisado",
        "manual_review_reason": "CONFLICT",
        "availability_rechecked": "CONFLICT",
        "resolution_note": "Se movió el show a las 18:00 con el cliente.",
    }


@pytest.mark.parametrize(
    "now_available",
    [AvailabilityStatus.AVAILABLE, AvailabilityStatus.REQUIRES_MANUAL_APPROVAL],
)
async def test_conflict_that_was_resolved_is_approved_without_a_note(
    now_available: AvailabilityStatus,
) -> None:
    use_case, payment, _, audit_port, _ = _approval(ManualReviewReason.CONFLICT, now_available)
    result = await _approve(use_case, payment)
    assert result.validation_status is PaymentValidationStatus.VERIFIED
    entry = audit_port.record.await_args.args[0]
    assert entry.new_values["availability_rechecked"] == now_available.value
    assert "resolution_note" not in entry.new_values


@pytest.mark.parametrize("reason", [ManualReviewReason.MISMATCH, ManualReviewReason.LATE_APPROVAL])
async def test_reviews_whose_slot_was_never_checked_also_revalidate(
    reason: ManualReviewReason,
) -> None:
    use_case, payment, *_ = _approval(reason, AvailabilityStatus.CONFLICT)
    with pytest.raises(SlotStillInConflictError):
        await _approve(use_case, payment)


@pytest.mark.parametrize("reason", [ManualReviewReason.OVERBOOKED, None])
async def test_overbooking_is_approved_as_before_without_revalidating(
    reason: ManualReviewReason | None,
) -> None:
    use_case, payment, events, audit_port, _ = _approval(reason, AvailabilityStatus.CONFLICT)

    result = await _approve(use_case, payment)

    assert result.validation_status is PaymentValidationStatus.VERIFIED
    assert events.calls == [{"check_availability": False, "accept": events.calls[0]["accept"]}]
    entry = audit_port.record.await_args.args[0]
    assert "availability_rechecked" not in entry.new_values
    if reason is None:
        assert entry.new_values == {"validation_status": "VERIFIED", "notes": "Revisado"}


async def test_explicit_event_keeps_the_previous_behaviour_even_in_conflict() -> None:
    use_case, payment, events, _, _ = _approval(
        ManualReviewReason.CONFLICT, AvailabilityStatus.CONFLICT
    )
    result = await _approve(use_case, payment, event_id=uuid4())
    assert result.validation_status is PaymentValidationStatus.VERIFIED
    assert events.calls == []


# --- VerifyPayment ---------------------------------------------------------------------------


def _verify(
    availability: AvailabilityStatus,
) -> tuple[VerifyPaymentUseCase, Payment, AsyncMock, InMemoryState]:
    state = InMemoryState()
    quote = make_quote()
    state.quotes[quote.id] = quote
    state.availability[quote.id] = availability
    payment = _payment(PaymentValidationStatus.PENDING_VERIFICATION, None, quote.id)
    payments = AsyncMock()
    payments.get_by_id.return_value = payment
    payments.find_verified_advance.return_value = None
    contracts = AsyncMock()
    return (
        VerifyPaymentUseCase(payments, contracts, FakeQuoteEvents(state)),
        payment,
        contracts,
        state,
    )


@pytest.mark.parametrize(
    ("availability", "reason"),
    [
        (AvailabilityStatus.REQUIRES_MANUAL_APPROVAL, ManualReviewReason.OVERBOOKED),
        (AvailabilityStatus.CONFLICT, ManualReviewReason.CONFLICT),
    ],
)
async def test_verify_without_capacity_still_waits_for_approval_and_records_why(
    availability: AvailabilityStatus, reason: ManualReviewReason
) -> None:
    use_case, payment, contracts, state = _verify(availability)

    result = await use_case.execute(
        VerifyPaymentInput(payment_id=payment.id, action="VERIFIED", verified_by_user_id=uuid4())
    )

    assert result.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    assert result.event_id is None
    assert payment.manual_review_reason is reason
    assert state.events == {}
    contracts.issue_for_event.assert_not_awaited()


async def test_verify_with_capacity_creates_the_event_and_issues_the_contract() -> None:
    use_case, payment, contracts, state = _verify(AvailabilityStatus.AVAILABLE)
    user = uuid4()

    result = await use_case.execute(
        VerifyPaymentInput(payment_id=payment.id, action="VERIFIED", verified_by_user_id=user)
    )

    assert result.validation_status is PaymentValidationStatus.VERIFIED
    assert result.event_id == state.events[payment.quote_id]
    assert payment.verified_by_user_id == user and payment.manual_review_reason is None
    contracts.prepare_payment_event.assert_awaited_once_with(result.event_id, payment.quote_id)
    contracts.issue_for_event.assert_awaited_once_with(result.event_id, user)
