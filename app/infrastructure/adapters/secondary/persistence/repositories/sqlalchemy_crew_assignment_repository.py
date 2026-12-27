"""Repositorio de asignaciones de elenco con SQLAlchemy (RF-22, US-20)."""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.dtos.crew_assignment_dto import AssignableCrewDTO, CrewAssignmentDTO
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError
from app.domain.services.crew_schedule_service import NeighbourShow
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.service_category import ServiceCategory
from app.infrastructure.adapters.secondary.persistence.mappers.event_mapper import event_to_domain
from app.infrastructure.adapters.secondary.persistence.models.catalog_models import (
    CrewModel,
    PackageModel,
)
from app.infrastructure.adapters.secondary.persistence.models.event_model import EventModel
from app.infrastructure.adapters.secondary.persistence.models.event_resource_models import (
    CrewAssignmentModel,
)
from app.infrastructure.adapters.secondary.persistence.models.quote_model import QuoteModel


def _to_dto(row: CrewAssignmentModel) -> CrewAssignmentDTO:
    return CrewAssignmentDTO(
        id=row.id,
        event_id=row.event_id,
        crew_id=row.crew_id,
        transit_interval_minutes=row.transit_interval_minutes,
        transit_interval_overridden=row.transit_interval_overridden,
    )


class SqlAlchemyCrewAssignmentRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, assignment_id: UUID) -> CrewAssignmentDTO | None:
        row = await self._session.get(CrewAssignmentModel, assignment_id)
        return _to_dto(row) if row is not None else None

    async def override_transit_interval(
        self, assignment_id: UUID, *, transit_interval_minutes: int
    ) -> CrewAssignmentDTO:
        row = await self._session.get(CrewAssignmentModel, assignment_id)
        if row is None:
            raise ResourceNotFoundError(f"La asignación {assignment_id} no existe")
        row.transit_interval_minutes = transit_interval_minutes
        row.transit_interval_overridden = True
        await self._session.flush()
        return _to_dto(row)

    async def find_crew(self, crew_id: UUID) -> AssignableCrewDTO | None:
        row = await self._session.get(CrewModel, crew_id)
        if row is None:
            return None
        return AssignableCrewDTO(row.id, ServiceCategory(row.service_category), row.is_active)

    async def get_package_category(self, quote_id: UUID) -> ServiceCategory | None:
        category = await self._session.scalar(
            select(PackageModel.service_category)
            .join(QuoteModel, QuoteModel.package_id == PackageModel.id)
            .where(QuoteModel.id == quote_id)
        )
        return ServiceCategory(category) if category is not None else None

    async def is_assigned(self, event_id: UUID, crew_id: UUID) -> bool:
        found = await self._session.scalar(
            select(CrewAssignmentModel.id).where(
                CrewAssignmentModel.event_id == event_id,
                CrewAssignmentModel.crew_id == crew_id,
            )
        )
        return found is not None

    async def list_neighbours(
        self, crew_id: UUID, *, excluding_event_id: UUID
    ) -> tuple[NeighbourShow, ...]:
        rows = (
            await self._session.execute(
                select(CrewAssignmentModel.transit_interval_minutes, EventModel)
                .join(EventModel, CrewAssignmentModel.event_id == EventModel.id)
                .where(
                    CrewAssignmentModel.crew_id == crew_id,
                    EventModel.id != excluding_event_id,
                    EventModel.status != EventStatus.CANCELLED.value,
                )
            )
        ).all()
        return tuple(
            NeighbourShow(event_to_domain(event).time_window, interval) for interval, event in rows
        )

    async def add(
        self, event_id: UUID, crew_id: UUID, *, transit_interval_minutes: int, overridden: bool
    ) -> CrewAssignmentDTO:
        row = CrewAssignmentModel(
            event_id=event_id,
            crew_id=crew_id,
            transit_interval_minutes=transit_interval_minutes,
            transit_interval_overridden=overridden,
        )
        self._session.add(row)
        await self._session.flush()
        return _to_dto(row)

    async def delete(self, assignment_id: UUID) -> None:
        row = await self._session.get(CrewAssignmentModel, assignment_id)
        if row is not None:
            await self._session.delete(row)
            await self._session.flush()
