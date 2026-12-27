"""DTO de asignación de elenco a evento (tabla ``crew_assignments``)."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from app.domain.value_objects.service_category import ServiceCategory


@dataclass(frozen=True)
class CrewAssignmentDTO:
    """Fila de ``crew_assignments`` relevante para los overrides de RF-22."""

    id: UUID
    event_id: UUID
    crew_id: UUID
    transit_interval_minutes: int | None
    transit_interval_overridden: bool


@dataclass(frozen=True)
class AssignCrewInput:
    event_id: UUID
    crew_id: UUID
    actor_id: UUID
    transit_interval_override_minutes: int | None = None
    reason: str | None = None


@dataclass(frozen=True)
class AssignableCrewDTO:
    """Datos del elenco que condicionan su asignación."""

    id: UUID
    service_category: ServiceCategory
    is_active: bool
