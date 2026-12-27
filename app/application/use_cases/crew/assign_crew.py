"""RF-09 / RF-10: asigna y quita elencos de un evento (RN-05, RF-22).

Ambas operaciones toman primero el candado de disponibilidad y después la fila del evento,
de modo que dos asignaciones concurrentes se evalúan una tras otra. La transacción la
confirma el llamador.
"""

from uuid import UUID

from app.application.dtos.crew_assignment_dto import AssignCrewInput, CrewAssignmentDTO
from app.application.ports.output.crew_assignment_repository_port import (
    ICrewAssignmentPlanningPort,
)
from app.application.ports.output.event_repository_port import IEventRepositoryPort
from app.application.services.audit_service import AuditService
from app.domain.entities.event import Event
from app.domain.exceptions.event_exceptions import InvalidEventStateError
from app.domain.exceptions.resource_exceptions import (
    DuplicateResourceError,
    ResourceNotFoundError,
    ValidationError,
)
from app.domain.services.crew_schedule_service import CREW_EDITABLE_STATUSES, ensure_crew_fits


async def _lock_event(events: IEventRepositoryPort, event_id: UUID) -> Event:
    await events.lock_availability()
    event = await events.get_by_id_for_update(event_id)
    if event is None:
        raise ResourceNotFoundError("El evento no existe.")
    return event


def _ensure_editable(event: Event) -> None:
    if event.status not in CREW_EDITABLE_STATUSES:
        raise InvalidEventStateError(
            f"El evento está {event.status.value}: ya no admite cambios de elenco."
        )


class AssignCrewUseCase:
    def __init__(
        self,
        assignments: ICrewAssignmentPlanningPort,
        events: IEventRepositoryPort,
        audit: AuditService,
        *,
        default_interval_minutes: int,
    ) -> None:
        self._assignments, self._events, self._audit = assignments, events, audit
        self._default_interval_minutes = default_interval_minutes

    async def execute(self, dto: AssignCrewInput) -> CrewAssignmentDTO:
        event = await _lock_event(self._events, dto.event_id)
        _ensure_editable(event)
        crew = await self._assignments.find_crew(dto.crew_id)
        if crew is None:
            raise ResourceNotFoundError("Elenco no encontrado")
        if not crew.is_active:
            raise ValidationError("El elenco está inactivo.")
        if crew.service_category != await self._assignments.get_package_category(event.quote_id):
            raise ValidationError("La categoría del elenco no coincide con la del paquete.")
        if await self._assignments.is_assigned(event.id, crew.id):
            raise DuplicateResourceError("El elenco ya está asignado a este evento.")

        override = dto.transit_interval_override_minutes
        ensure_crew_fits(
            event.time_window,
            await self._assignments.list_neighbours(crew.id, excluding_event_id=event.id),
            default_interval_minutes=self._default_interval_minutes,
            override_minutes=override,
        )
        assignment = await self._assignments.add(
            event.id,
            crew.id,
            transit_interval_minutes=(
                self._default_interval_minutes if override is None else override
            ),
            overridden=override is not None,
        )
        if override is not None:
            await self._audit.record(
                action="OVERRIDE_TRANSIT_INTERVAL",
                entity_name="crew_assignments",
                entity_id=assignment.id,
                user_id=dto.actor_id,
                old_values={"minimum_interval_minutes": self._default_interval_minutes},
                new_values={
                    "event_id": str(event.id),
                    "crew_id": str(crew.id),
                    "transit_interval_minutes": override,
                    "transit_interval_overridden": True,
                    "reason": dto.reason,
                },
            )
        return assignment


class RemoveCrewAssignmentUseCase:
    def __init__(
        self, assignments: ICrewAssignmentPlanningPort, events: IEventRepositoryPort
    ) -> None:
        self._assignments, self._events = assignments, events

    async def execute(self, event_id: UUID, assignment_id: UUID) -> None:
        event = await _lock_event(self._events, event_id)
        assignment = await self._assignments.get_by_id(assignment_id)
        if assignment is None or assignment.event_id != event.id:
            raise ResourceNotFoundError("Asignación de elenco no encontrada")
        _ensure_editable(event)
        await self._assignments.delete(assignment.id)
