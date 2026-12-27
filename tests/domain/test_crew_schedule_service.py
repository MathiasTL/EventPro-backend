"""Regla pura de solape y holgura entre shows de un mismo elenco (RN-05)."""

from datetime import date, time

import pytest

from app.domain.exceptions.event_exceptions import (
    CrewScheduleOverlapError,
    TransitIntervalInsufficientError,
)
from app.domain.services.crew_schedule_service import NeighbourShow, ensure_crew_fits
from app.domain.value_objects.time_window import TimeWindow

DAY = date(2026, 10, 15)
# Show propuesto: 18:00 a 19:00.
NEW = TimeWindow.from_event(DAY, time(18), time(19))


def show(start: time, end: time, interval: int | None = None, day: date = DAY) -> NeighbourShow:
    return NeighbourShow(TimeWindow.from_event(day, start, end), interval)


def fits(*neighbours: NeighbourShow, override: int | None = None, window=NEW) -> None:
    ensure_crew_fits(window, neighbours, default_interval_minutes=70, override_minutes=override)


def failing_gap(*neighbours: NeighbourShow, override: int | None = None) -> tuple[int, int]:
    with pytest.raises(TransitIntervalInsufficientError) as error:
        fits(*neighbours, override=override)
    return error.value.minimum_interval_minutes, error.value.available_interval_minutes


@pytest.mark.parametrize(
    "start,end",
    [(time(18), time(19)), (time(17), time(18, 1)), (time(18, 59), time(20))],
)
@pytest.mark.parametrize("override", [None, 0])
def test_overlap_is_rejected_even_with_override(start, end, override):
    with pytest.raises(CrewScheduleOverlapError):
        fits(show(start, end), override=override)


@pytest.mark.parametrize(
    "neighbour", [show(time(17), time(18)), show(time(19), time(20))], ids=["prev", "next"]
)
def test_touching_windows_are_a_tight_gap_and_not_an_overlap(neighbour):
    assert failing_gap(neighbour) == (70, 0)
    fits(neighbour, override=0)


@pytest.mark.parametrize(
    "neighbour", [show(time(15), time(16, 50)), show(time(20, 10), time(21))], ids=["prev", "next"]
)
def test_gap_exactly_at_the_minimum_fits(neighbour):
    fits(neighbour)


@pytest.mark.parametrize(
    "neighbour", [show(time(15), time(16, 51)), show(time(20, 9), time(21))], ids=["prev", "next"]
)
def test_one_minute_less_than_the_minimum_is_rejected(neighbour):
    assert failing_gap(neighbour) == (70, 69)


def test_next_show_stored_interval_is_required():
    fits(show(time(19, 30), time(21), interval=30))
    assert failing_gap(show(time(20, 30), time(21), interval=120)) == (120, 90)


def test_previous_show_stored_interval_is_ignored():
    fits(show(time(15), time(16, 50), interval=500))


def test_override_replaces_both_minimums():
    previous, following = show(time(16), time(17, 30)), show(time(19, 30), time(21), interval=200)
    fits(previous, following, override=30)
    assert failing_gap(previous, following, override=31) == (31, 30)


def test_override_never_raises_the_minimum_of_the_next_show():
    previous, following = show(time(16), time(17)), show(time(19, 45), time(21), interval=45)
    fits(previous, following, override=60)


def test_smallest_failing_gap_is_reported():
    assert failing_gap(show(time(16), time(17, 30)), show(time(19, 10), time(21))) == (70, 10)


def test_only_the_adjacent_shows_matter():
    far = show(time(22), time(23), interval=600)
    fits(far, show(time(20, 10), time(21)), show(time(12), time(13)))


def test_midnight_crossing_between_dates():
    late = TimeWindow.from_event(DAY, time(23), time(0, 30))
    next_day = date(2026, 10, 16)
    with pytest.raises(CrewScheduleOverlapError):
        fits(show(time(0), time(1), day=next_day), window=late)
    with pytest.raises(TransitIntervalInsufficientError):
        fits(show(time(1, 39), time(3), day=next_day), window=late)
    fits(show(time(1, 40), time(3), day=next_day), window=late)
