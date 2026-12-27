"""Casos de uso de asignación y retiro de elencos."""

from datetime import time
from uuid import uuid4

import pytest

from app.application.dtos.crew_assignment_dto import AssignCrewInput
from app.domain.exceptions.event_exceptions import (
    CrewScheduleOverlapError,
    InvalidEventStateError,
    TransitIntervalInsufficientError,
)
from app.domain.exceptions.resource_exceptions import (
    DuplicateResourceError,
    ResourceNotFoundError,
    ValidationError,
)
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.service_category import ServiceCategory
from tests.crew_assignment_support import (
    FakeCrewPlanning,
    RecordingAuditPort,
    assign_use_case,
    remove_use_case,
)
from tests.event_support import make_event

ACTOR = uuid4()
ALLOWED = (EventStatus.AWAITING_SIGNATURE, EventStatus.SCHEDULED, EventStatus.AWAITING_BALANCE)
REJECTED = tuple(status for status in EventStatus if status not in ALLOWED)


def setup(status=EventStatus.SCHEDULED):
    event = make_event(status=status)  # 2026-10-15, 21:30 a 22:30
    repo = FakeCrewPlanning(event)
    return event, repo, repo.add_crew(), RecordingAuditPort()


async def assign(repo, audit, event_id, crew_id, override=None, reason=None):
    return await assign_use_case(repo, audit).execute(
        AssignCrewInput(event_id, crew_id, ACTOR, override, reason)
    )


@pytest.mark.parametrize("status", ALLOWED)
async def test_assigns_with_default_interval_under_both_locks(status):
    event, repo, crew, audit = setup(status)
    result = await assign(repo, audit, event.id, crew.id)
    assert repo.assignments[result.id] == result
    assert (result.event_id, result.crew_id) == (event.id, crew.id)
    assert (result.transit_interval_minutes, result.transit_interval_overridden) == (70, False)
    assert repo.calls == ["advisory", "event", "crew", "neighbours"]
    assert audit.entries == []


@pytest.mark.parametrize("status", REJECTED)
async def test_rejects_states_that_no_longer_admit_changes(status):
    event, repo, crew, audit = setup(status)
    with pytest.raises(InvalidEventStateError):
        await assign(repo, audit, event.id, crew.id)
    assert repo.assignments == {}


async def test_missing_event_or_crew_is_not_found():
    event, repo, crew, audit = setup()
    for event_id, crew_id in ((uuid4(), crew.id), (event.id, uuid4())):
        with pytest.raises(ResourceNotFoundError):
            await assign(repo, audit, event_id, crew_id)
    assert repo.assignments == {}


@pytest.mark.parametrize("changes", [{"is_active": False}, {"service_category": "DJ"}])
async def test_rejects_inactive_crew_or_wrong_category(changes):
    event, repo, _, audit = setup()
    if "service_category" in changes:
        changes = {"service_category": ServiceCategory.DJ}
    crew = repo.add_crew(**changes)
    with pytest.raises(ValidationError):
        await assign(repo, audit, event.id, crew.id)
    assert repo.assignments == {}


async def test_rejects_duplicate_but_allows_a_second_crew():
    event, repo, crew, audit = setup()
    await assign(repo, audit, event.id, crew.id)
    with pytest.raises(DuplicateResourceError):
        await assign(repo, audit, event.id, crew.id)
    await assign(repo, audit, event.id, repo.add_crew().id)
    assert len(repo.assignments) == 2


async def test_cancelled_neighbours_are_ignored():
    event, repo, crew, audit = setup()
    repo.add_show(crew.id, status=EventStatus.CANCELLED)
    await assign(repo, audit, event.id, crew.id)


async def test_overlap_counts_extra_minutes_and_has_no_override():
    event, repo, crew, audit = setup()
    repo.add_show(crew.id, start_time=time(20), end_time=time(21), extra_minutes_total=31)
    with pytest.raises(CrewScheduleOverlapError):
        await assign(repo, audit, event.id, crew.id, 0, "Están al lado")
    assert audit.entries == []


async def test_tight_gap_is_rejected_then_accepted_with_an_audited_override():
    event, repo, crew, audit = setup()
    previous = repo.add_show(crew.id, start_time=time(19, 30), end_time=time(20, 30))
    with pytest.raises(TransitIntervalInsufficientError) as error:
        await assign(repo, audit, event.id, crew.id)
    assert error.value.available_interval_minutes == 60

    result = await assign(repo, audit, event.id, crew.id, 60, "Ruta confirmada")

    assert (result.transit_interval_minutes, result.transit_interval_overridden) == (60, True)
    assert repo.assignments[previous.id] == previous
    [entry] = audit.entries
    assert (entry.action, entry.entity_name) == ("OVERRIDE_TRANSIT_INTERVAL", "crew_assignments")
    assert (entry.entity_id, entry.user_id) == (result.id, ACTOR)
    assert entry.old_values == {"minimum_interval_minutes": 70}
    assert entry.new_values == {
        "event_id": str(event.id),
        "crew_id": str(crew.id),
        "transit_interval_minutes": 60,
        "transit_interval_overridden": True,
        "reason": "Ruta confirmada",
    }


async def test_override_that_does_not_fit_the_real_gap_is_rejected():
    event, repo, crew, audit = setup()
    repo.add_show(crew.id, start_time=time(19, 30), end_time=time(20, 30))
    with pytest.raises(TransitIntervalInsufficientError) as error:
        await assign(repo, audit, event.id, crew.id, 61, "No alcanza")
    assert error.value.minimum_interval_minutes == 61
    assert audit.entries == []


async def test_next_show_stored_interval_applies_and_is_not_modified():
    event, repo, crew, audit = setup()
    following = repo.add_show(crew.id, interval=100, start_time=time(23, 59), end_time=time(1))
    with pytest.raises(TransitIntervalInsufficientError):
        await assign(repo, audit, event.id, crew.id)
    assert repo.assignments == {following.id: following}


@pytest.mark.parametrize("status", ALLOWED)
async def test_removes_under_both_locks_even_with_an_inactive_crew(status):
    event, repo, _, _ = setup(status)
    crew = repo.add_crew(is_active=False)
    row = await repo.add(event.id, crew.id, transit_interval_minutes=70, overridden=False)
    await remove_use_case(repo).execute(event.id, row.id)
    assert repo.assignments == {}
    assert repo.calls == ["advisory", "event"]


@pytest.mark.parametrize("status", REJECTED)
async def test_removal_is_rejected_after_the_show_starts_or_ends(status):
    event, repo, crew, _ = setup(status)
    row = await repo.add(event.id, crew.id, transit_interval_minutes=70, overridden=False)
    with pytest.raises(InvalidEventStateError):
        await remove_use_case(repo).execute(event.id, row.id)
    assert repo.assignments == {row.id: row}


async def test_removal_of_missing_or_foreign_assignment_is_not_found():
    event, repo, crew, _ = setup()
    foreign = repo.add_show(crew.id)
    for event_id, assignment_id in (
        (event.id, foreign.id),
        (event.id, uuid4()),
        (uuid4(), uuid4()),
    ):
        with pytest.raises(ResourceNotFoundError):
            await remove_use_case(repo).execute(event_id, assignment_id)
    assert foreign.id in repo.assignments
