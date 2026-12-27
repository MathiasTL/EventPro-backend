from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from app.application.dtos.crew_assignment_dto import AssignableCrewDTO, CrewAssignmentDTO
from app.domain.services.crew_schedule_service import NeighbourShow
from app.domain.value_objects.service_category import ServiceCategory


class ICrewAssignmentRepositoryPort(Protocol):
    """Persistencia de ``crew_assignments`` para el override de intervalo (RF-22, US-20)."""

    async def get_by_id(self, assignment_id: UUID) -> CrewAssignmentDTO | None:
        """Devuelve la asignación, o None si no existe."""

    async def override_transit_interval(
        self, assignment_id: UUID, *, transit_interval_minutes: int
    ) -> CrewAssignmentDTO:
        """Sobrescribe el intervalo y marca ``transit_interval_overridden = true``.

        Lanza ``ResourceNotFoundError`` si la asignación no existe.
        """


class ICrewAssignmentPlanningPort(Protocol):
    """Lecturas y escrituras para asignar y quitar elencos, en la transacción del llamador."""

    async def get_by_id(self, assignment_id: UUID) -> CrewAssignmentDTO | None:
        """Devuelve la asignación, o None si no existe."""

    async def find_crew(self, crew_id: UUID) -> AssignableCrewDTO | None:
        """Devuelve el elenco, activo o no, o None si no existe."""

    async def get_package_category(self, quote_id: UUID) -> ServiceCategory | None:
        """Categoría del paquete cotizado."""

    async def is_assigned(self, event_id: UUID, crew_id: UUID) -> bool:
        """Indica si el elenco ya está asignado al evento."""

    async def list_neighbours(
        self, crew_id: UUID, *, excluding_event_id: UUID
    ) -> Sequence[NeighbourShow]:
        """Todos los demás eventos no cancelados del elenco, de cualquier fecha."""

    async def add(
        self, event_id: UUID, crew_id: UUID, *, transit_interval_minutes: int, overridden: bool
    ) -> CrewAssignmentDTO:
        """Crea la asignación."""

    async def delete(self, assignment_id: UUID) -> None:
        """Elimina la asignación."""
