"""Asignación de elencos contra PostgreSQL 16 real: transacción, candados y lecturas."""

from __future__ import annotations

import asyncio
from datetime import time
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.application.dtos.crew_assignment_dto import AssignCrewInput, CrewAssignmentDTO
from app.application.services.audit_service import AuditService
from app.application.use_cases.crew.assign_crew import (
    AssignCrewUseCase,
    RemoveCrewAssignmentUseCase,
)
from app.domain.exceptions.event_exceptions import CrewScheduleOverlapError
from app.domain.exceptions.resource_exceptions import DuplicateResourceError
from app.domain.value_objects.event_status import EventStatus
from app.infrastructure.adapters.secondary.persistence.audit_log_adapter import (
    SessionAuditRecorder,
)
from app.infrastructure.adapters.secondary.persistence.catalog_admin_repository import (
    SqlAlchemyCrewAdminRepository,
)
from app.infrastructure.adapters.secondary.persistence.database import build_engine
from app.infrastructure.adapters.secondary.persistence.mappers.event_mapper import event_to_model
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_crew_assignment_repository import (  # noqa: E501
    SqlAlchemyCrewAssignmentRepository,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_event_repository import (  # noqa: E501
    SqlAlchemyEventRepository,
)
from tests.event_support import make_event
from tests.integration._support import insert_quotes, insert_user, run_migrations

pytestmark = pytest.mark.integration

Factory = async_sessionmaker[AsyncSession]


@pytest.fixture(scope="module")
def migrated_url(database_url: str) -> str:
    run_migrations(database_url)
    return database_url


@pytest.fixture
async def engine(migrated_url: str):
    engine = build_engine(migrated_url)
    yield engine
    await engine.dispose()


@pytest.fixture
def factory(engine: AsyncEngine) -> Factory:
    return async_sessionmaker(engine, expire_on_commit=False)


async def _event(engine: AsyncEngine, factory: Factory, **changes: object) -> UUID:
    event = make_event(status=EventStatus.SCHEDULED, **changes)
    await insert_quotes(engine, [event.quote_id])
    async with factory() as session, session.begin():
        session.add(event_to_model(event))
    return event.id


async def _crew(engine: AsyncEngine, user_id: UUID | None = None) -> UUID:
    async with engine.begin() as connection:
        return await connection.scalar(
            text(
                "INSERT INTO crews (user_id, leader_name, phone, service_category) "
                "VALUES (:user, 'Elenco', '51900000000', 'SHOW') RETURNING id"
            ),
            {"user": user_id},
        )


async def _assign(
    factory: Factory, event_id: UUID, crew_id: UUID, actor: UUID, override: int | None = None
) -> CrewAssignmentDTO:
    async with factory() as session, session.begin():
        use_case = AssignCrewUseCase(
            SqlAlchemyCrewAssignmentRepository(session),
            SqlAlchemyEventRepository(session),
            AuditService(SessionAuditRecorder(session)),
            default_interval_minutes=70,
        )
        reason = None if override is None else "Ruta confirmada"
        return await use_case.execute(AssignCrewInput(event_id, crew_id, actor, override, reason))


async def _count(engine: AsyncEngine, table_and_filter: str, value: UUID) -> int:
    async with engine.connect() as connection:
        return await connection.scalar(
            text(f"SELECT count(*) FROM {table_and_filter} = :value"), {"value": value}
        )


async def test_assignment_and_override_audit_persist_then_removal_deletes(
    engine: AsyncEngine, factory: Factory
) -> None:
    actor = await insert_user(engine, "ENCARGADO")
    crew = await _crew(engine)
    first = await _event(engine, factory, start_time=time(19, 30), end_time=time(20, 30))
    second = await _event(engine, factory)
    await _assign(factory, first, crew, actor)

    result = await _assign(factory, second, crew, actor, override=60)

    assert (result.transit_interval_minutes, result.transit_interval_overridden) == (60, True)
    assert await _count(engine, "crew_assignments WHERE crew_id", crew) == 2
    assert await _count(engine, "audit_logs WHERE entity_id", result.id) == 1
    async with factory() as session, session.begin():
        await RemoveCrewAssignmentUseCase(
            SqlAlchemyCrewAssignmentRepository(session), SqlAlchemyEventRepository(session)
        ).execute(second, result.id)
    assert await _count(engine, "crew_assignments WHERE crew_id", crew) == 1


@pytest.mark.parametrize("same_event", [True, False], ids=["duplicate", "overlap"])
async def test_concurrent_assignments_accept_only_one(
    engine: AsyncEngine, factory: Factory, same_event: bool
) -> None:
    actor = await insert_user(engine, "ENCARGADO")
    crew = await _crew(engine)
    first = await _event(engine, factory)
    second = first if same_event else await _event(engine, factory)

    results = await asyncio.gather(
        _assign(factory, first, crew, actor),
        _assign(factory, second, crew, actor),
        return_exceptions=True,
    )

    [error] = [result for result in results if isinstance(result, BaseException)]
    assert isinstance(error, DuplicateResourceError if same_event else CrewScheduleOverlapError)
    assert await _count(engine, "crew_assignments WHERE crew_id", crew) == 1


async def test_lists_only_active_operators_with_their_linked_crew(
    engine: AsyncEngine, factory: Factory
) -> None:
    linked = await insert_user(engine, "OPERADOR")
    free = await insert_user(engine, "OPERADOR")
    inactive = await insert_user(engine, "OPERADOR")
    staff = await insert_user(engine, "ENCARGADO")
    crew = await _crew(engine, linked)
    async with engine.begin() as connection:
        await connection.execute(
            text("UPDATE users SET is_active = false WHERE id = :id"), {"id": inactive}
        )
    async with factory() as session:
        operators = await SqlAlchemyCrewAdminRepository(session).list_operators()
    found = {row.user_id: row.crew_id for row in operators}
    assert found[linked] == crew
    assert found[free] is None
    assert not {inactive, staff, uuid4()} & found.keys()
