"""Payment con medio MERCADO_PAGO (spec 10, 9.1): verificación por el sistema y duplicados."""

from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from uuid import uuid4

import pytest

from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentAuditStatus,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.exceptions.payment_exceptions import InvalidPaymentStateError
from app.domain.exceptions.resource_exceptions import ValidationError
from app.domain.value_objects.money import Money

APPROVED_AT = datetime(2026, 12, 1, 15, 30, tzinfo=UTC)


def _mp(**changes) -> Payment:
    payment = Payment.from_mercado_pago(
        quote_id=uuid4(),
        amount=Money(Decimal("120.00")),
        mp_payment_id="1234567890",
        mp_date_approved=APPROVED_AT,
    )
    for name, value in changes.items():
        setattr(payment, name, value)
    return payment


def _yape(**changes) -> Payment:
    values: dict = {
        "quote_id": uuid4(),
        "concept": PaymentConcept.ADVANCE,
        "payment_method": PaymentMethod.YAPE,
        "amount": Money(Decimal("120.00")),
        "evidence_path": "evidence/receipt.png",
    }
    values.update(changes)
    return Payment(**values)


def test_from_mercado_pago_is_a_pending_advance_without_evidence() -> None:
    payment = _mp()
    assert payment.concept is PaymentConcept.ADVANCE
    assert payment.payment_method is PaymentMethod.MERCADO_PAGO
    assert payment.is_mercado_pago
    assert payment.evidence_path is None
    assert payment.validation_status is PaymentValidationStatus.PENDING_VERIFICATION
    assert payment.mp_payment_id == "1234567890"
    assert payment.mp_date_approved == APPROVED_AT
    assert payment.manual_review_reason is None


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"evidence_path": "evidence/x.png"}, "no lleva evidence_path"),
        ({"mp_payment_id": None}, "exige mp_payment_id"),
        ({"mp_payment_id": "  "}, "exige mp_payment_id"),
        ({"mp_date_approved": None}, "zona horaria"),
        ({"mp_date_approved": datetime(2026, 12, 1, 15, 30)}, "zona horaria"),
    ],
)
def test_mercado_pago_requires_its_own_fields(changes: dict, message: str) -> None:
    values: dict = {
        "quote_id": uuid4(),
        "concept": PaymentConcept.ADVANCE,
        "payment_method": PaymentMethod.MERCADO_PAGO,
        "amount": Money(Decimal("120.00")),
        "evidence_path": None,
        "mp_payment_id": "1234567890",
        "mp_date_approved": APPROVED_AT,
    }
    values.update(changes)
    with pytest.raises(ValidationError, match=message):
        Payment(**values)


def test_mercado_pago_only_pays_the_advance() -> None:
    with pytest.raises(ValidationError, match="solo cobra el adelanto"):
        Payment(
            quote_id=uuid4(),
            event_id=uuid4(),
            concept=PaymentConcept.BALANCE,
            payment_method=PaymentMethod.MERCADO_PAGO,
            amount=Money(Decimal("120.00")),
            evidence_path=None,
            mp_payment_id="1",
            mp_date_approved=APPROVED_AT,
            validation_status=PaymentValidationStatus.VERIFIED,
            registered_by_user_id=uuid4(),
            audit_status=PaymentAuditStatus.UNREVIEWED,
        )


@pytest.mark.parametrize("evidence", [None, "", "   "])
def test_other_methods_still_require_evidence(evidence: str | None) -> None:
    with pytest.raises(ValidationError, match="evidence_path"):
        _yape(evidence_path=evidence)


@pytest.mark.parametrize("changes", [{"mp_payment_id": "123"}, {"mp_date_approved": APPROVED_AT}])
def test_other_methods_reject_mercado_pago_data(changes: dict) -> None:
    with pytest.raises(ValidationError, match="Solo un pago de Mercado Pago"):
        _yape(**changes)


def test_verify_by_system_verifies_without_user() -> None:
    payment = _mp()
    event_id = uuid4()
    lima = timezone(timedelta(hours=-5))
    payment.verify_by_system(
        event_id=event_id, verified_at=datetime(2026, 12, 1, 10, 31, tzinfo=lima)
    )
    assert payment.validation_status is PaymentValidationStatus.VERIFIED
    assert payment.verified_by_user_id is None
    assert payment.verified_at == datetime(2026, 12, 1, 15, 31, tzinfo=UTC)
    assert payment.verified_at.tzinfo is UTC
    assert payment.event_id == event_id
    assert payment.rejection_reason is None


def test_verify_by_system_rejects_other_methods() -> None:
    with pytest.raises(InvalidPaymentStateError, match="Mercado Pago"):
        _yape().verify_by_system(event_id=uuid4(), verified_at=datetime.now(UTC))


def test_verify_by_system_requires_pending_payment() -> None:
    payment = _mp()
    payment.require_manual_approval(ManualReviewReason.OVERBOOKED)
    with pytest.raises(InvalidPaymentStateError, match="pendiente"):
        payment.verify_by_system(event_id=uuid4(), verified_at=datetime.now(UTC))


def test_verify_by_system_requires_aware_instant() -> None:
    with pytest.raises(ValidationError, match="zona horaria"):
        _mp().verify_by_system(event_id=uuid4(), verified_at=datetime(2026, 12, 1, 10, 0))


def test_verified_without_user_is_still_rejected_for_manual_methods() -> None:
    with pytest.raises(ValidationError, match="verified_by_user_id"):
        _yape(validation_status=PaymentValidationStatus.VERIFIED, event_id=uuid4())


def test_verified_mercado_pago_payment_can_be_rebuilt_without_user() -> None:
    """El mapper reconstruye un pago verificado por el sistema sin violar invariantes."""

    payment = Payment(
        quote_id=uuid4(),
        event_id=uuid4(),
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.MERCADO_PAGO,
        amount=Money(Decimal("120.00")),
        evidence_path=None,
        mp_payment_id="99",
        mp_date_approved=APPROVED_AT,
        validation_status=PaymentValidationStatus.VERIFIED,
        verified_at=APPROVED_AT,
    )
    assert payment.verified_by_user_id is None


@pytest.mark.parametrize(
    "reason",
    [
        ManualReviewReason.OVERBOOKED,
        ManualReviewReason.CONFLICT,
        ManualReviewReason.MISMATCH,
        ManualReviewReason.LATE_APPROVAL,
    ],
)
def test_require_manual_approval_records_reason(reason: ManualReviewReason) -> None:
    payment = _mp()
    payment.require_manual_approval(reason)
    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    assert payment.manual_review_reason is reason


def test_require_manual_approval_without_reason_keeps_previous_behaviour() -> None:
    payment = _yape()
    payment.require_manual_approval()
    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    assert payment.manual_review_reason is None


def test_require_manual_approval_rejects_duplicate_reason() -> None:
    with pytest.raises(ValidationError, match="mark_duplicate"):
        _mp().require_manual_approval(ManualReviewReason.DUPLICATE)


def test_manual_review_reason_is_only_for_advances() -> None:
    with pytest.raises(ValidationError, match="motivo de revisión"):
        Payment(
            quote_id=uuid4(),
            event_id=uuid4(),
            concept=PaymentConcept.BALANCE,
            payment_method=PaymentMethod.CASH,
            amount=Money(Decimal("50.00")),
            evidence_path="evidence/x.png",
            validation_status=PaymentValidationStatus.VERIFIED,
            registered_by_user_id=uuid4(),
            audit_status=PaymentAuditStatus.UNREVIEWED,
            manual_review_reason=ManualReviewReason.CONFLICT,
        )


def test_overbooked_mercado_pago_payment_is_approved_by_a_person() -> None:
    payment = _mp()
    payment.require_manual_approval(ManualReviewReason.OVERBOOKED)
    user_id = uuid4()
    payment.approve_overbooked(
        verified_by_user_id=user_id, event_id=uuid4(), approved_at=datetime.now(UTC)
    )
    assert payment.validation_status is PaymentValidationStatus.VERIFIED
    assert payment.verified_by_user_id == user_id
    assert payment.manual_review_reason is ManualReviewReason.OVERBOOKED


def test_duplicate_goes_to_refund_pending_without_event_then_refunded() -> None:
    payment = _mp()
    payment.mark_duplicate()
    assert payment.validation_status is PaymentValidationStatus.REFUND_PENDING
    assert payment.manual_review_reason is ManualReviewReason.DUPLICATE
    assert payment.event_id is None
    payment.confirm_refund()
    assert payment.validation_status is PaymentValidationStatus.REFUNDED
    assert payment.verified_by_user_id is None


def test_manual_duplicate_requires_the_deciding_manager() -> None:
    with pytest.raises(ValidationError, match="encargado"):
        _yape().mark_duplicate()


@pytest.mark.parametrize("manual_approval", [False, True])
def test_manual_duplicate_goes_to_refund_pending_then_refunded(manual_approval: bool) -> None:
    payment = _yape()
    if manual_approval:
        payment.require_manual_approval(ManualReviewReason.OVERBOOKED)
    user_id = uuid4()
    payment.mark_duplicate(decided_by_user_id=user_id)
    assert payment.validation_status is PaymentValidationStatus.REFUND_PENDING
    assert payment.manual_review_reason is ManualReviewReason.DUPLICATE
    assert payment.verified_by_user_id == user_id
    payment.confirm_refund()
    # Se puede volver a leer de la base: REFUNDED manual con quien decidió.
    Payment(**{**payment.__dict__})
    assert payment.validation_status is PaymentValidationStatus.REFUNDED


def test_mercado_pago_duplicate_cannot_come_from_manual_approval() -> None:
    payment = _mp()
    payment.require_manual_approval(ManualReviewReason.CONFLICT)
    with pytest.raises(InvalidPaymentStateError, match="pendiente"):
        payment.mark_duplicate()


def test_mark_duplicate_rejects_verified_manual_advance() -> None:
    payment = _yape()
    payment.verify(verified_by_user_id=uuid4(), event_id=None, verified_at=datetime.now(UTC))
    with pytest.raises(InvalidPaymentStateError, match="pendiente"):
        payment.mark_duplicate(decided_by_user_id=uuid4())


def test_mark_duplicate_requires_pending_payment() -> None:
    payment = _mp()
    payment.verify_by_system(event_id=uuid4(), verified_at=datetime.now(UTC))
    with pytest.raises(InvalidPaymentStateError, match="pendiente"):
        payment.mark_duplicate()
