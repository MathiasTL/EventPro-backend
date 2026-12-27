"""Dobles en memoria de la asignación de elencos."""

from dataclasses import replace
from uuid import UUID, uuid4

from app.application.dtos.crew_assignment_dto import AssignableCrewDTO, CrewAssignmentDTO
from app.application.services.audit_service import AuditService
from app.application.use_cases.crew.assign_crew import (
    AssignCrewUseCase,
    RemoveCrewAssignmentUseCase,
)
from app.domain.entities.audit_log import AuditLog
from app.domain.entities.event import Event
from app.domain.services.crew_schedule_service import NeighbourShow
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.service_category import ServiceCategory
from tests.event_support import make_event


class FakeCrewPlanning:
    def __init__(self, *events: Event, calls: list[str] | None = None) -> None:
        self.events = {event.id: event for event in events}
        self.crews: dict[UUID, AssignableCrewDTO] = {}
        self.assignments: dict[UUID, CrewAssignmentDTO] = {}
        self.category = ServiceCategory.SHOW
        self.calls: list[str] = []

    async def lock_availability(self) -> None:
        self.calls.append("advisory")

    async def get_by_id_for_update(self, event_id: UUID) -> Event | None:
        self.calls.append("event")
        return self.events.get(event_id)

    async def find_crew(self, crew_id: UUID) -> AssignableCrewDTO | None:
        self.calls.append("crew")
        return self.crews.get(crew_id)

    async def get_package_category(self, quote_id: UUID) -> ServiceCategory | None:
        return self.category

    async def is_assigned(self, event_id: UUID, crew_id: UUID) -> bool:
        return any(
            row.event_id == event_id and row.crew_id == crew_id for row in self.assignments.values()
        )

    async def list_neighbours(
        self, crew_id: UUID, *, excluding_event_id: UUID
    ) -> tuple[NeighbourShow, ...]:
        self.calls.append("neighbours")
        return tuple(
            NeighbourShow(self.events[row.event_id].time_window, row.transit_interval_minutes)
            for row in self.assignments.values()
            if row.crew_id == crew_id
            and row.event_id != excluding_event_id
            and self.events[row.event_id].status is not EventStatus.CANCELLED
        )

    async def add(
        self, event_id: UUID, crew_id: UUID, *, transit_interval_minutes: int, overridden: bool
    ) -> CrewAssignmentDTO:
        row = CrewAssignmentDTO(uuid4(), event_id, crew_id, transit_interval_minutes, overridden)
        self.assignments[row.id] = row
        return row

    async def get_by_id(self, assignment_id: UUID) -> CrewAssignmentDTO | None:
        return self.assignments.get(assignment_id)

    async def delete(self, assignment_id: UUID) -> None:
        del self.assignments[assignment_id]

    def add_crew(self, **changes: object) -> AssignableCrewDTO:
        crew = replace(AssignableCrewDTO(uuid4(), ServiceCategory.SHOW, True), **changes)
        self.crews[crew.id] = crew
        return crew

    def add_show(
        self, crew_id: UUID, *, interval: int | None = None, **event_changes: object
    ) -> CrewAssignmentDTO:
        event = make_event(**event_changes)
        self.events[event.id] = event
        row = CrewAssignmentDTO(uuid4(), event.id, crew_id, interval, False)
        self.assignments[row.id] = row
        return row


class RecordingAuditPort:
    def __init__(self) -> None:
        self.entries: list[AuditLog] = []

    async def record(self, entry: AuditLog) -> None:
        self.entries.append(entry)


def assign_use_case(repo: FakeCrewPlanning, audit: RecordingAuditPort) -> AssignCrewUseCase:
    return AssignCrewUseCase(repo, repo, AuditService(audit), default_interval_minutes=70)


def remove_use_case(repo: FakeCrewPlanning) -> RemoveCrewAssignmentUseCase:
    return RemoveCrewAssignmentUseCase(repo, repo)
