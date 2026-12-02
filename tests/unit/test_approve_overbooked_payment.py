"""Pruebas unitarias de ApproveOverbookedPaymentUseCase (RF-20, US-10)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.dtos.override_dto import (
    ApproveOverbookedInput,
    OverbookedDecision,
)
from app.application.ports.output.quote_event_port import QuoteEventResult
from app.application.services.audit_service import AuditService
from app.application.use_cases.payment.approve_overbooked_payment import (
    ApproveOverbookedPaymentUseCase,
)
from app.domain.entities.payment import (
    InvalidPaymentStateError,
    Payment,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError, ValidationError
from app.domain.value_objects.money import Money


def _payment(status: PaymentValidationStatus) -> Payment:
    return Payment(
        quote_id=uuid4(),
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(Decimal("100.00")),
        evidence_path="uploads/advance.jpg",
        validation_status=status,
    )


def _use_case(
    payment: Payment | None,
) -> tuple[ApproveOverbookedPaymentUseCase, AsyncMock, AsyncMock, AsyncMock]:
    payments = AsyncMock()
    payments.get_by_id.return_value = payment
    payments.find_verified_advance.return_value = None
    audit_port = AsyncMock()
    events = AsyncMock()
    return (
        ApproveOverbookedPaymentUseCase(payments, AuditService(audit_port), events),
        payments,
        audit_port,
        events,
    )


def test_approve_overbooked_moves_payment_to_verified() -> None:
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    use_case, payments, audit_port, events = _use_case(payment)
    event_id = uuid4()
    user_id = uuid4()

    result = asyncio.run(
        use_case.execute(
            ApproveOverbookedInput(
                payment_id=payment.id,
                decision=OverbookedDecision.APPROVE,
                decided_by_user_id=user_id,
                notes="Se contrató elenco adicional freelance.",
                event_id=event_id,
            )
        )
    )

    events.get_by_id_for_update.assert_awaited_once_with(event_id)
    assert payment.validation_status is PaymentValidationStatus.VERIFIED
    assert payment.verified_by_user_id == user_id
    assert result.event_created_id == event_id
    payments.save.assert_awaited_once()
    entry = audit_port.record.await_args.args[0]
    assert entry.action == "APPROVE_OVERBOOKED_PAYMENT"
    assert entry.entity_id == payment.id
    assert entry.old_values == {"validation_status": "REQUIRES_MANUAL_APPROVAL"}


def test_reject_overbooked_moves_payment_to_refund_pending() -> None:
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    use_case, payments, audit_port, _events = _use_case(payment)

    result = asyncio.run(
        use_case.execute(
            ApproveOverbookedInput(
                payment_id=payment.id,
                decision=OverbookedDecision.REJECT,
                decided_by_user_id=uuid4(),
                notes="Sin elenco de respaldo.",
            )
        )
    )

    assert payment.validation_status is PaymentValidationStatus.REFUND_PENDING
    assert result.event_created_id is None
    payments.save.assert_awaited_once()
    entry = audit_port.record.await_args.args[0]
    assert entry.action == "REJECT_OVERBOOKED_PAYMENT"


def test_missing_payment_raises() -> None:
    use_case, _payments, _audit_port, _events = _use_case(None)
    with pytest.raises(ResourceNotFoundError):
        asyncio.run(
            use_case.execute(
                ApproveOverbookedInput(
                    payment_id=uuid4(),
                    decision=OverbookedDecision.APPROVE,
                    decided_by_user_id=uuid4(),
                    event_id=uuid4(),
                )
            )
        )


def test_unknown_event_does_not_persist_payment() -> None:
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    use_case, payments, audit_port, events = _use_case(payment)
    events.get_by_id_for_update.return_value = None
    event_id = uuid4()

    with pytest.raises(ResourceNotFoundError, match="Evento no encontrado"):
        asyncio.run(
            use_case.execute(
                ApproveOverbookedInput(
                    payment_id=payment.id,
                    decision=OverbookedDecision.APPROVE,
                    decided_by_user_id=uuid4(),
                    event_id=event_id,
                )
            )
        )

    events.get_by_id_for_update.assert_awaited_once_with(event_id)
    payments.save.assert_not_awaited()
    audit_port.record.assert_not_awaited()
    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL


def test_approval_requires_event_id() -> None:
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    use_case, payments, _audit_port, events = _use_case(payment)
    with pytest.raises(ValidationError, match="event_id"):
        asyncio.run(
            use_case.execute(
                ApproveOverbookedInput(
                    payment_id=payment.id,
                    decision=OverbookedDecision.APPROVE,
                    decided_by_user_id=uuid4(),
                )
            )
        )
    events.get_by_id_for_update.assert_not_awaited()
    payments.save.assert_not_awaited()


def test_payment_not_awaiting_manual_approval_raises() -> None:
    payment = _payment(PaymentValidationStatus.PENDING_VERIFICATION)
    use_case, _payments, _audit_port, _events = _use_case(payment)
    with pytest.raises(InvalidPaymentStateError):
        asyncio.run(
            use_case.execute(
                ApproveOverbookedInput(
                    payment_id=payment.id,
                    decision=OverbookedDecision.APPROVE,
                    decided_by_user_id=uuid4(),
                    event_id=uuid4(),
                )
            )
        )


def test_approve_without_event_id_creates_event_skipping_availability() -> None:
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    payments = AsyncMock()
    payments.get_by_id.return_value = payment
    payments.find_verified_advance.return_value = None
    created = uuid4()
    provisioner = AsyncMock()
    provisioner.ensure_event.return_value = QuoteEventResult(created, None)
    contracts = AsyncMock()
    use_case = ApproveOverbookedPaymentUseCase(
        payments, AuditService(AsyncMock()), AsyncMock(), contracts, provisioner
    )

    result = asyncio.run(
        use_case.execute(
            ApproveOverbookedInput(
                payment_id=payment.id,
                decision=OverbookedDecision.APPROVE,
                decided_by_user_id=uuid4(),
            )
        )
    )

    provisioner.ensure_event.assert_awaited_once_with(payment.quote_id, check_availability=False)
    contracts.issue_for_event.assert_awaited_once()
    assert contracts.issue_for_event.await_args.args[0] == created
    assert payment.event_id == created and result.event_created_id == created
    assert payment.validation_status is PaymentValidationStatus.VERIFIED


def test_approve_without_event_id_and_without_provisioner_still_requires_it() -> None:
    payment = _payment(PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL)
    use_case, _payments, _audit, _events = _use_case(payment)
    with pytest.raises(ValidationError):
        asyncio.run(
            use_case.execute(
                ApproveOverbookedInput(
                    payment_id=payment.id,
                    decision=OverbookedDecision.APPROVE,
                    decided_by_user_id=uuid4(),
                )
            )
        )
