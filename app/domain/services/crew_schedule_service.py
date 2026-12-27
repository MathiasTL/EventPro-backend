"""Regla de agenda de un elenco al asignarlo a un evento (RN-05, RF-22)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from app.domain.exceptions.event_exceptions import (
    CrewScheduleOverlapError,
    TransitIntervalInsufficientError,
)
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.time_window import TimeWindow

# Antes de que empiece el show: únicos estados en que se asignan o quitan elencos.
CREW_EDITABLE_STATUSES = frozenset(
    {EventStatus.AWAITING_SIGNATURE, EventStatus.SCHEDULED, EventStatus.AWAITING_BALANCE}
)


@dataclass(frozen=True)
class NeighbourShow:
    """Otro evento del elenco y el intervalo mínimo guardado en su asignación."""

    window: TimeWindow
    transit_interval_minutes: int | None


def ensure_crew_fits(
    window: TimeWindow,
    neighbours: Sequence[NeighbourShow],
    *,
    default_interval_minutes: int,
    override_minutes: int | None = None,
) -> None:
    """Rechaza solapes y holguras insuficientes contra el show anterior y el siguiente.

    El intervalo previo al show siguiente es el guardado en la asignación de este. Un
    ``override_minutes`` reemplaza el mínimo previo y reduce el del show siguiente si era
    mayor, pero nunca permite un solape. Si fallan las dos holguras se informa la menor.
    """

    if any(show.window.overlaps(window) for show in neighbours):
        raise CrewScheduleOverlapError("El elenco tiene otro evento que se cruza con este horario.")

    gaps: list[tuple[int, int]] = []  # (holgura disponible, mínimo requerido)
    previous = [show for show in neighbours if show.window.end <= window.start]
    if previous:
        last = max(previous, key=lambda show: show.window.end)
        required = default_interval_minutes if override_minutes is None else override_minutes
        gaps.append((last.window.gap_minutes_before(window), required))
    following = [show for show in neighbours if show.window.start >= window.end]
    if following:
        first = min(following, key=lambda show: show.window.start)
        stored = first.transit_interval_minutes
        required = default_interval_minutes if stored is None else stored
        if override_minutes is not None:
            required = min(required, override_minutes)
        gaps.append((window.gap_minutes_before(first.window), required))

    failing = [gap for gap in gaps if gap[0] < gap[1]]
    if failing:
        available, required = min(failing)
        raise TransitIntervalInsufficientError(
            minimum_interval_minutes=required, available_interval_minutes=available
        )
