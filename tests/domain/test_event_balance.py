from copy import deepcopy
from datetime import datetime
from decimal import Decimal

import pytest

from app.domain.exceptions.event_exceptions import (
    BalanceAmountMismatchError,
    InvalidEventStateError,
)
from app.domain.exceptions.resource_exceptions import ValidationError
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.money import Money
from tests.event_support import make_event
from tests.start_event_support import STARTED_AT


def money(value: str) -> Money:
    return Money(Decimal(value))


def collect(event, amount="980.50", verified="0", started_at=STARTED_AT):
    event.collect_balance_and_start(
        verified_balance_amount=money(verified),
        collected_amount=money(amount),
        started_at=started_at,
    )


@pytest.mark.parametrize("status", [EventStatus.SCHEDULED, EventStatus.AWAITING_BALANCE])
def test_exact_amount_starts_the_show(status):
    event = make_event(status=status)
    collect(event)
    assert event.status is EventStatus.IN_PROGRESS
    assert event.actual_start_time == STARTED_AT
    assert event.pre_show_balance_paid == money("980.50")


def test_previous_verified_amount_is_not_counted_twice():
    event = make_event(status=EventStatus.SCHEDULED, pre_show_balance_paid=money("480.50"))
    collect(event, amount="500", verified="480.50")
    assert event.pre_show_balance_paid == money("980.50")


@pytest.mark.parametrize("amount", ["980.49", "980.51", "0", "-980.50"])
def test_other_amounts_are_rejected_without_changes(amount):
    event = make_event(status=EventStatus.SCHEDULED)
    original = deepcopy(event)
    with pytest.raises(BalanceAmountMismatchError) as error:
        collect(event, amount=amount)
    assert error.value.code == "balance-amount-mismatch"
    assert event == original


@pytest.mark.parametrize("verified", ["980.50", "1000"])
def test_nothing_outstanding_is_an_invalid_state(verified):
    event = make_event(status=EventStatus.SCHEDULED)
    original = deepcopy(event)
    with pytest.raises(InvalidEventStateError):
        collect(event, verified=verified)
    assert event == original


@pytest.mark.parametrize(
    "status",
    [s for s in EventStatus if s not in (EventStatus.SCHEDULED, EventStatus.AWAITING_BALANCE)],
)
def test_non_startable_states_are_rejected(status):
    event = make_event(status=status)
    original = deepcopy(event)
    with pytest.raises(InvalidEventStateError):
        collect(event, amount="1")
    assert event == original


def test_naive_start_time_leaves_the_event_untouched():
    event = make_event(status=EventStatus.SCHEDULED)
    original = deepcopy(event)
    with pytest.raises(ValidationError):
        collect(event, started_at=datetime(2026, 10, 15, 21, 35))
    assert event == original
