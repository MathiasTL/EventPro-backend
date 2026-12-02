"""``approvable``: el panel solo ofrece aprobar si no fallaría siempre (punto 4 del PR #64)."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.dtos.payment_dto import ApprovalBlocker, QuoteApprovalFacts
from app.application.use_cases.payment.payment_approvability import approval_blocker
from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.entities.quote import QuoteStatus
from app.domain.value_objects.money import Money


def _yape(
    status: PaymentValidationStatus = PaymentValidationStatus.PENDING_VERIFICATION,
) -> Payment:
    payment = Payment(
        quote_id=uuid4(),
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(Decimal("10.00")),
        evidence_path="uploads/advance.jpg",
    )
    if status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL:
        payment.require_manual_approval(ManualReviewReason.LATE_APPROVAL)
    elif status is PaymentValidationStatus.VERIFIED:
        payment.verify(verified_by_user_id=uuid4(), event_id=None, verified_at=datetime.now(UTC))
    return payment


def _facts(
    status: QuoteStatus = QuoteStatus.PAYMENT_STARTED, *, has_event: bool = False, verified=None
) -> QuoteApprovalFacts:
    return QuoteApprovalFacts(status, has_event, verified)


@pytest.mark.parametrize(
    "status",
    [
        PaymentValidationStatus.PENDING_VERIFICATION,
        PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL,
    ],
)
def test_a_pending_advance_of_a_quote_awaiting_payment_is_approvable(
    status: PaymentValidationStatus,
) -> None:
    assert approval_blocker(_yape(status), _facts()) is None


@pytest.mark.parametrize(
    "quote_status",
    [QuoteStatus.EXPIRED, QuoteStatus.CANCELLED, QuoteStatus.SENT, QuoteStatus.CONVERTED],
)
def test_a_quote_that_no_longer_admits_the_event_blocks_the_approval(
    quote_status: QuoteStatus,
) -> None:
    payment = _yape(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    assert approval_blocker(payment, _facts(quote_status)) is ApprovalBlocker.QUOTE_NOT_CONVERTIBLE


def test_an_existing_event_is_reused_whatever_the_quote_status() -> None:
    payment = _yape()
    assert approval_blocker(payment, _facts(QuoteStatus.CONVERTED, has_event=True)) is None


def test_a_missing_quote_blocks_the_approval() -> None:
    assert approval_blocker(_yape(), None) is ApprovalBlocker.QUOTE_NOT_CONVERTIBLE


def test_another_verified_advance_blocks_the_approval() -> None:
    payment = _yape()
    blocker = approval_blocker(payment, _facts(has_event=True, verified=uuid4()))
    assert blocker is ApprovalBlocker.ADVANCE_ALREADY_VERIFIED


@pytest.mark.parametrize(
    "status",
    [PaymentValidationStatus.VERIFIED],
)
def test_a_resolved_payment_is_not_approvable(status: PaymentValidationStatus) -> None:
    payment = _yape(status)
    facts = _facts(has_event=True, verified=payment.id)
    assert approval_blocker(payment, facts) is ApprovalBlocker.PAYMENT_NOT_PENDING
