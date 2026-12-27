"""US-17 sobre PostgreSQL: cobro del saldo, adaptador real, atomicidad y concurrencia."""

import asyncio
from datetime import date, timedelta
from decimal import Decimal
from itertools import count
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import event as sqlalchemy_event
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.application.dtos.event_schedule_dto import ScheduleActor
from app.application.use_cases.event.collect_event_balance import CollectEventBalanceUseCase
from app.core.config import get_settings
from app.core.security import create_access_token
from app.domain.entities.payment import PaymentConcept
from app.domain.exceptions.event_exceptions import InvalidEventStateError
from app.domain.value_objects.event_status import EventStatus
from app.domain.value_objects.money import Money
from app.domain.value_objects.role import Role
from app.infrastructure.adapters.secondary.external_services.fake_schedule_adapters import (
    FakeCrewScheduleReadAdapter,
)
from app.infrastructure.adapters.secondary.persistence.database import build_engine, get_session
from app.infrastructure.adapters.secondary.persistence.mappers.event_mapper import event_to_model
from app.infrastructure.adapters.secondary.persistence.models.event_model import EventModel
from app.infrastructure.adapters.secondary.persistence.models.payment_model import PaymentModel
from app.infrastructure.adapters.secondary.persistence.repositories import (
    sqlalchemy_event_repository,
    sqlalchemy_pre_show_payment_verification,
)
from app.infrastructure.adapters.secondary.persistence.user_repository import (
    SQLAlchemyUserRepository,
)
from app.infrastructure.adapters.secondary.storage.local_evidence_storage import (
    LocalEvidenceStorage,
)
from app.infrastructure.di import containers
from app.main import create_app
from tests.balance_support import balance_input
from tests.event_support import make_event
from tests.extension_support import PNG_BYTES
from tests.start_event_support import STARTED_AT, FixedClock

from ._support import insert_quotes, insert_user, run_migrations

_SEED_COUNT = count()

pytestmark = pytest.mark.integration
SqlAlchemyEventRepository = sqlalchemy_event_repository.SqlAlchemyEventRepository
Verification = sqlalchemy_pre_show_payment_verification.SqlAlchemyPreShowPaymentVerification


def storage_at(tmp_path):
    return LocalEvidenceStorage(tmp_path, allowed_mime={"image/jpeg", "image/png", "image/webp"})


async def seed_event(factory):
    event = make_event(
        status=EventStatus.SCHEDULED,
        event_date=date(2026, 11, 1) + timedelta(days=next(_SEED_COUNT)),
    )
    await insert_quotes(factory.kw["bind"], [event.quote_id])
    actor = ScheduleActor(await insert_user(factory.kw["bind"], "ENCARGADO"), Role.ENCARGADO)
    async with factory() as session:
        session.add(event_to_model(event))
        await session.commit()
    return event, actor


def use_case(session, storage, repository=None):
    return CollectEventBalanceUseCase(
        repository or SqlAlchemyEventRepository(session),
        Verification(session),
        storage,
        FakeCrewScheduleReadAdapter(),
        FixedClock(),
    )


def payment_row(event, actor, **changes):
    values = dict(
        quote_id=event.quote_id,
        event_id=event.id,
        concept="BALANCE",
        payment_method="CASH",
        amount=Decimal("100"),
        evidence_path="evidence/test.png",
        validation_status="VERIFIED",
        audit_status="UNREVIEWED",
        registered_by_user_id=actor.user_id,
    )
    values.update(changes)
    return PaymentModel(**values)


async def balance_payments(session, event_id):
    return await session.scalar(
        select(func.count())
        .select_from(PaymentModel)
        .where(
            PaymentModel.event_id == event_id,
            PaymentModel.concept == PaymentConcept.BALANCE.value,
        )
    )


def test_real_adapter_sums_only_verified_balance_of_the_event(database_url):
    run_migrations(database_url)

    async def exercise():
        engine = build_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            event, actor = await seed_event(factory)
            other, _ = await seed_event(factory)
            async with factory() as session:
                assert await Verification(session).get_verified_balance_total(event.id) == (
                    Money.zero()
                )
                session.add_all(
                    [
                        payment_row(event, actor),
                        payment_row(
                            event,
                            actor,
                            amount=Decimal("50.25"),
                            audit_status="FLAGGED",
                            audit_notes="Revisar",
                            audited_at=STARTED_AT,
                        ),
                        payment_row(event, actor, concept="EXTENSION"),
                        payment_row(
                            event,
                            actor,
                            concept="ADVANCE",
                            audit_status=None,
                            verified_by_user_id=actor.user_id,
                        ),
                        payment_row(other, actor),
                    ]
                )
                await session.commit()
                assert await Verification(session).get_verified_balance_total(event.id) == (
                    Money(Decimal("150.25"))
                )
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_api_collects_starts_and_settles(database_url, tmp_path):
    run_migrations(database_url)

    async def exercise():
        engine = build_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        app = create_app()
        try:
            event, actor = await seed_event(factory)

            async def session_override():
                async with factory() as session:
                    yield session

            app.dependency_overrides[get_session] = session_override
            app.dependency_overrides[containers.get_user_repository] = lambda: (
                SQLAlchemyUserRepository(factory)
            )
            app.dependency_overrides[containers.get_clock_port] = FixedClock
            app.dependency_overrides[containers.get_extension_evidence_storage] = lambda: (
                storage_at(tmp_path)
            )
            token = create_access_token(
                subject=str(actor.user_id), role="ENCARGADO", secret_key=get_settings().secret_key
            )
            headers = {"Authorization": f"Bearer {token}"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:

                async def collect():
                    return await client.post(
                        f"/api/v1/events/{event.id}/check-in-and-collect",
                        headers=headers,
                        data={"amount": "980.50", "payment_method": "CASH"},
                        files={"evidence_file": ("photo.png", PNG_BYTES, "image/png")},
                    )

                response = await collect()
                assert response.status_code == 201, response.text
                assert (await collect()).status_code == 409
                closed = await client.post(f"/api/v1/events/{event.id}/settle", headers=headers)
                assert closed.status_code == 200, closed.text
            async with factory() as session:
                row = await session.get(EventModel, event.id)
                assert row.status == "SETTLED"
                assert row.actual_start_time == STARTED_AT
                assert row.pre_show_balance_paid == Decimal("980.50")
                assert await balance_payments(session, event.id) == 1
                payment = await session.scalar(
                    select(PaymentModel).where(PaymentModel.event_id == event.id)
                )
                assert payment.registered_by_user_id == actor.user_id
                assert payment.created_at == STARTED_AT
            assert len(list((tmp_path / "evidence").iterdir())) == 1
        finally:
            app.dependency_overrides.clear()
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["commit", "foreign-key", "stale-update"])
def test_failed_collection_rolls_back_both_writes_and_removes_evidence(
    database_url, tmp_path, failure
):
    run_migrations(database_url)

    async def exercise():
        engine = build_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        storage = storage_at(tmp_path)
        try:
            event, actor = await seed_event(factory)
            async with factory() as session:

                class StaleRepository(SqlAlchemyEventRepository):
                    async def save_start(self, event):
                        event.actual_start_time = None
                        await super().save_start(event)

                def reject_commit(_session):
                    raise RuntimeError("commit failed")

                if failure == "commit":
                    sqlalchemy_event.listen(session.sync_session, "before_commit", reject_commit)
                if failure == "foreign-key":
                    actor = ScheduleActor(uuid4(), Role.ENCARGADO)
                error = {
                    "commit": RuntimeError,
                    "foreign-key": IntegrityError,
                    "stale-update": InvalidEventStateError,
                }[failure]
                repository = StaleRepository(session) if failure == "stale-update" else None
                with pytest.raises(error):
                    await use_case(session, storage, repository).execute(
                        balance_input(event.id), actor
                    )
            assert list((tmp_path / "evidence").iterdir()) == []
            async with factory() as session:
                row = await session.get(EventModel, event.id)
                assert row.status == "SCHEDULED"
                assert row.actual_start_time is None
                assert row.pre_show_balance_paid == 0
                assert await balance_payments(session, event.id) == 0
        finally:
            await engine.dispose()

    asyncio.run(exercise())


def test_concurrent_collections_create_exactly_one_payment(database_url, tmp_path):
    run_migrations(database_url)

    async def exercise():
        engine = build_engine(database_url)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        storage = storage_at(tmp_path)
        first_locked, second_query, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        tasks = []

        def observe(_conn, _cursor, statement, _parameters, _context, _executemany):
            if len(tasks) > 1 and asyncio.current_task() is tasks[1] and "FOR UPDATE" in statement:
                second_query.set()

        try:
            event, actor = await seed_event(factory)

            class BlockingRepository(SqlAlchemyEventRepository):
                async def get_by_id_for_update(self, event_id):
                    found = await super().get_by_id_for_update(event_id)
                    first_locked.set()
                    await release.wait()
                    return found

            async def attempt(is_first):
                async with factory() as session:
                    repository = BlockingRepository(session) if is_first else None
                    try:
                        return await use_case(session, storage, repository).execute(
                            balance_input(event.id), actor
                        )
                    except InvalidEventStateError as exc:
                        return exc

            sqlalchemy_event.listen(engine.sync_engine, "before_cursor_execute", observe)
            tasks.append(asyncio.create_task(attempt(True)))
            await asyncio.wait_for(first_locked.wait(), timeout=10)
            tasks.append(asyncio.create_task(attempt(False)))
            await asyncio.wait_for(second_query.wait(), timeout=10)
            assert not tasks[1].done()
            release.set()
            winner, loser = await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)
            assert winner.status is EventStatus.IN_PROGRESS
            assert isinstance(loser, InvalidEventStateError)
            async with factory() as session:
                assert await balance_payments(session, event.id) == 1
            assert len(list((tmp_path / "evidence").iterdir())) == 1
        finally:
            release.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await engine.dispose()

    asyncio.run(exercise())
