from copy import deepcopy
from decimal import Decimal
from uuid import uuid4

import pytest

from app.application.dtos.event_schedule_dto import ScheduleActor
from app.application.use_cases.event.collect_event_balance import CollectEventBalanceUseCase
from app.application.use_cases.event.settle_event import SettleEventUseCase
from app.domain.entities.payment import (
    PaymentAuditStatus,
    PaymentConcept,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.exceptions.event_exceptions import (
    BalanceAmountMismatchError,
    InvalidEventStateError,
)
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError, ValidationError
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.money import Money
from app.domain.value_objects.role import Role
from app.infrastructure.adapters.secondary.external_services.fake_schedule_adapters import (
    FakeCrewScheduleReadAdapter,
)
from tests.balance_support import FakeBalanceRepository, RepositoryPayments, balance_input
from tests.event_support import make_event
from tests.extension_support import RecordingEvidenceStorage
from tests.start_event_support import STARTED_AT, FixedClock


def setup(status=EventStatus.SCHEDULED, role=Role.ENCARGADO, repo_type=FakeBalanceRepository):
    event = make_event(status=status)
    actor = ScheduleActor(uuid4(), role)
    repo, storage = repo_type((event,)), RecordingEvidenceStorage()
    payments = RepositoryPayments(repo)
    crews = FakeCrewScheduleReadAdapter(
        assigned_events_by_user={actor.user_id: frozenset({event.id})}
    )
    use_case = CollectEventBalanceUseCase(repo, payments, storage, crews, FixedClock())
    return event, actor, repo, storage, payments, crews, use_case


def assert_untouched(event, repo, storage):
    assert repo.events[event.id] == event
    assert repo.payments == repo.saves == []
    assert storage.deleted == storage.paths


@pytest.mark.parametrize("role", list(Role))
@pytest.mark.parametrize("status", [EventStatus.SCHEDULED, EventStatus.AWAITING_BALANCE])
async def test_collect_registers_payment_starts_and_allows_settlement(role, status):
    event, actor, repo, storage, payments, crews, use_case = setup(status, role)
    result = await use_case.execute(balance_input(event.id), actor)
    [payment] = repo.payments
    assert result.event_id == event.id
    assert result.status is EventStatus.IN_PROGRESS
    assert result.show_started_at == STARTED_AT
    assert result.payment.payment_id == payment.id
    assert result.payment.amount == Decimal("980.50")
    assert payment.concept is PaymentConcept.BALANCE
    assert payment.validation_status is PaymentValidationStatus.VERIFIED
    assert payment.audit_status is PaymentAuditStatus.UNREVIEWED
    assert payment.registered_by_user_id == actor.user_id
    assert payment.verified_at is payment.verified_by_user_id is None
    assert (payment.event_id, payment.quote_id) == (event.id, event.quote_id)
    assert payment.created_at == STARTED_AT
    assert payment.evidence_path == storage.paths[0]
    assert storage.deleted == []
    # El total verificado se lee después de bloquear la fila.
    assert payments.loads_at_read == [1]
    assert repo.events[event.id].pre_show_balance_paid == Money(Decimal("980.50"))
    closed = await SettleEventUseCase(repo, crews, FixedClock()).execute(event.id, actor)
    assert closed.status is EventStatus.SETTLED


async def test_second_submit_is_rejected_and_creates_no_second_payment():
    event, actor, repo, storage, _, _, use_case = setup()
    await use_case.execute(balance_input(event.id), actor)
    repo_paths = len(storage.paths)
    with pytest.raises(InvalidEventStateError):
        await use_case.execute(balance_input(event.id), actor)
    assert len(repo.payments) == 1
    assert len(storage.paths) == repo_paths + 1
    assert storage.deleted == [storage.paths[-1]]


@pytest.mark.parametrize("amount", ["980.49", "980.51"])
async def test_wrong_amount_removes_evidence(amount):
    event, actor, repo, storage, _, _, use_case = setup()
    with pytest.raises(BalanceAmountMismatchError):
        await use_case.execute(balance_input(event.id, amount=Decimal(amount)), actor)
    assert_untouched(event, repo, storage)


async def test_nothing_outstanding_removes_evidence():
    event, actor, repo, storage, payments, crews, _ = setup()
    payments = RepositoryPayments(repo, {event.id: Money(Decimal("980.50"))})
    use_case = CollectEventBalanceUseCase(repo, payments, storage, crews, FixedClock())
    with pytest.raises(InvalidEventStateError):
        await use_case.execute(balance_input(event.id), actor)
    assert_untouched(event, repo, storage)


async def test_wrong_state_removes_evidence_without_reading_payments():
    event, actor, repo, storage, payments, _, use_case = setup(EventStatus.AWAITING_SIGNATURE)
    with pytest.raises(InvalidEventStateError):
        await use_case.execute(balance_input(event.id), actor)
    assert payments.calls == []
    assert_untouched(event, repo, storage)


@pytest.mark.parametrize(
    "changes",
    [
        dict(amount=Decimal("0")),
        dict(amount=Decimal("-1")),
        dict(amount=Decimal("980.505")),
        dict(amount=Decimal("NaN")),
        dict(amount=Decimal("1E+100")),
        dict(payment_method=PaymentMethod.UNSPECIFIED),
        dict(transaction_reference=" "),
        dict(transaction_reference="x" * 61),
        dict(evidence_data=b""),
        dict(evidence_data=b"0" * (5 * 1024 * 1024 + 1)),
    ],
)
async def test_invalid_input_is_rejected_before_storing(changes):
    event, actor, repo, storage, _, _, use_case = setup()
    with pytest.raises(ValidationError):
        await use_case.execute(balance_input(event.id, **changes), actor)
    assert storage.paths == repo.loads == repo.payments == []


async def test_operator_outside_scope_is_not_found_before_load_or_storage():
    event, _, repo, storage, _, _, use_case = setup()
    with pytest.raises(ResourceNotFoundError):
        await use_case.execute(balance_input(event.id), ScheduleActor(uuid4(), Role.OPERADOR))
    assert repo.loads == storage.paths == repo.saves == []


async def test_missing_event_removes_evidence():
    _, actor, repo, storage, _, _, use_case = setup()
    with pytest.raises(ResourceNotFoundError):
        await use_case.execute(balance_input(uuid4()), actor)
    assert storage.deleted == storage.paths
    assert repo.payments == []


async def test_storage_failure_changes_nothing():
    event, actor, repo, storage, _, _, use_case = setup()
    storage.fail_store = True
    with pytest.raises(ValueError, match="storage failed"):
        await use_case.execute(balance_input(event.id), actor)
    assert repo.events[event.id] == event
    assert repo.loads == repo.payments == storage.deleted == []


@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_persistence_failure_rolls_back_and_preserves_original_error(cleanup_fails):
    event, actor, repo, storage, _, _, use_case = setup()
    original = deepcopy(event)
    repo.fail_save, storage.fail_delete = True, cleanup_fails
    with pytest.raises(RuntimeError, match="persistir"):
        await use_case.execute(balance_input(event.id), actor)
    assert repo.rollbacks == 1
    assert_untouched(original, repo, storage)


async def test_evidence_is_kept_when_commit_succeeded_but_acknowledgement_failed():
    class LostAcknowledgementRepository(FakeBalanceRepository):
        async def save_balance_collection(self, event, payment):
            await super().save_balance_collection(event, payment)
            raise RuntimeError("commit acknowledgement lost")

    event, actor, repo, storage, _, _, use_case = setup(repo_type=LostAcknowledgementRepository)
    with pytest.raises(RuntimeError, match="acknowledgement"):
        await use_case.execute(balance_input(event.id), actor)
    assert repo.payments[0].evidence_path == storage.paths[0]
    assert storage.deleted == []
