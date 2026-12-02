"""Migración 0012_mercado_pago_link y persistencia de pagos y links de Mercado Pago (spec 10).

PostgreSQL 16 real: restricciones de la tabla payments, unicidad de ``mp_payment_id`` (4.9),
la tabla quote_payment_links, el ida y vuelta del mapper y la reversibilidad de la migración.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from alembic import command
from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentMethod,
    PaymentValidationStatus,
)
from app.domain.entities.payment_link import PaymentLink, PaymentLinkStatus
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.persistence.database import build_engine
from app.infrastructure.adapters.secondary.persistence.mappers.payment_mapper import (
    payment_to_model,
)
from app.infrastructure.adapters.secondary.persistence.models import Base
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_link_repository import (  # noqa: E501
    SqlAlchemyPaymentLinkRepository,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_repository import (  # noqa: E501
    SqlAlchemyPaymentRepository,
)

from ._support import insert_quotes, insert_user

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2]
_APPROVED_AT = datetime(2026, 12, 1, 15, 30, tzinfo=UTC)


def _config(database_url: str) -> Config:
    config = Config(str(_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", database_url)
    return config


def _with_engine(database_url: str, work: Callable[[AsyncEngine], Awaitable[Any]]) -> Any:
    async def runner() -> Any:
        engine = build_engine(database_url)
        try:
            return await work(engine)
        finally:
            await engine.dispose()

    return asyncio.run(runner())


def _mp_payment(quote_id: UUID, mp_payment_id: str = "1234567890") -> Payment:
    return Payment.from_mercado_pago(
        quote_id=quote_id,
        amount=Money(Decimal("10.00")),
        mp_payment_id=mp_payment_id,
        mp_date_approved=_APPROVED_AT,
    )


def _link(quote_id: UUID, preference_id: str = "pref-1") -> PaymentLink:
    return PaymentLink(
        quote_id=quote_id,
        preference_id=preference_id,
        checkout_url=f"https://www.mercadopago.com.pe/checkout/v1/redirect?pref_id={preference_id}",
        expires_at=_APPROVED_AT + timedelta(hours=12),
    )


async def _insert_raw(engine: AsyncEngine, quote_id: UUID, **columns: Any) -> None:
    values: dict[str, Any] = {
        "quote_id": quote_id,
        "concept": "ADVANCE",
        "payment_method": "YAPE",
        "amount": Decimal("10.00"),
        "evidence_path": "evidence/receipt.png",
        "mp_payment_id": None,
        "mp_date_approved": None,
        "manual_review_reason": None,
    }
    values.update(columns)
    names = ", ".join(values)
    params = ", ".join(f":{name}" for name in values)
    async with engine.begin() as connection:
        await connection.execute(text(f"INSERT INTO payments ({names}) VALUES ({params})"), values)


def test_mercado_pago_payments_round_trip_and_constraints(database_url: str) -> None:
    command.upgrade(_config(database_url), "head")

    async def exercise(engine: AsyncEngine) -> None:
        verified_quote, duplicate_quote, review_quote = uuid4(), uuid4(), uuid4()
        await insert_quotes(engine, [verified_quote, duplicate_quote, review_quote])
        factory = async_sessionmaker(engine, expire_on_commit=False)

        verified = _mp_payment(verified_quote, "111")
        async with factory() as session:
            await SqlAlchemyPaymentRepository(session).save(verified)
        # Reconstruye y actualiza a VERIFIED sin usuario (verificación por el sistema).
        event_id = await _insert_event(engine, verified_quote)
        async with factory() as session:
            repo = SqlAlchemyPaymentRepository(session)
            loaded = await repo.get_by_id(verified.id)
            assert loaded is not None
            assert loaded.payment_method is PaymentMethod.MERCADO_PAGO
            assert loaded.evidence_path is None
            assert loaded.mp_payment_id == "111"
            assert loaded.mp_date_approved == _APPROVED_AT
            loaded.verify_by_system(event_id=event_id, verified_at=datetime.now(UTC))
            await repo.save(loaded)
        async with factory() as session:
            reloaded = await SqlAlchemyPaymentRepository(session).get_by_id(verified.id)
            assert reloaded is not None
            assert reloaded.validation_status is PaymentValidationStatus.VERIFIED
            assert reloaded.verified_by_user_id is None
            assert reloaded.event_id == event_id

        duplicate = _mp_payment(duplicate_quote, "222")
        duplicate.mark_duplicate()
        review = _mp_payment(review_quote, "333")
        review.require_manual_approval(ManualReviewReason.CONFLICT)
        async with factory() as session:
            repo = SqlAlchemyPaymentRepository(session)
            await repo.save(duplicate)
            await repo.save(review)
        async with factory() as session:
            repo = SqlAlchemyPaymentRepository(session)
            loaded_duplicate = await repo.get_by_id(duplicate.id)
            loaded_review = await repo.get_by_id(review.id)
            assert loaded_duplicate is not None and loaded_review is not None
            assert loaded_duplicate.validation_status is PaymentValidationStatus.REFUND_PENDING
            assert loaded_duplicate.manual_review_reason is ManualReviewReason.DUPLICATE
            assert loaded_review.manual_review_reason is ManualReviewReason.CONFLICT

        # 4.9: el mismo pago de Mercado Pago no se registra dos veces.
        async with factory() as session:
            session.add(payment_to_model(_mp_payment(review_quote, "111")))
            with pytest.raises(IntegrityError):
                await session.commit()

        quote_id = uuid4()
        await insert_quotes(engine, [quote_id])
        # Los medios manuales siguen admitiendo varios pagos sin id de Mercado Pago.
        await _insert_raw(engine, quote_id)
        await _insert_raw(engine, quote_id, payment_method="UNSPECIFIED")
        invalid_rows: list[dict[str, Any]] = [
            # Mercado Pago sin id, con imagen o sin fecha de aprobación.
            {
                "payment_method": "MERCADO_PAGO",
                "evidence_path": None,
                "mp_date_approved": _APPROVED_AT,
            },
            {
                "payment_method": "MERCADO_PAGO",
                "mp_payment_id": "444",
                "mp_date_approved": _APPROVED_AT,
            },
            {"payment_method": "MERCADO_PAGO", "evidence_path": None, "mp_payment_id": "555"},
            # Otros medios sin imagen o con id de Mercado Pago.
            {"evidence_path": None},
            {"mp_payment_id": "666"},
            # Motivo desconocido.
            {"manual_review_reason": "WHATEVER"},
            {"payment_method": "PAYPAL"},
        ]
        for columns in invalid_rows:
            with pytest.raises(IntegrityError):
                await _insert_raw(engine, quote_id, **columns)

        # Un cobro en el lugar no puede ser de Mercado Pago ni llevar motivo de revisión.
        event_for_balance = await _insert_event(engine, quote_id)
        user_id = await _insert_user(engine)
        for columns in (
            {
                "payment_method": "MERCADO_PAGO",
                "evidence_path": None,
                "mp_payment_id": "777",
                "mp_date_approved": _APPROVED_AT,
            },
            {"manual_review_reason": "CONFLICT"},
        ):
            with pytest.raises(IntegrityError):
                await _insert_raw(
                    engine,
                    quote_id,
                    concept="BALANCE",
                    validation_status="VERIFIED",
                    audit_status="UNREVIEWED",
                    event_id=event_for_balance,
                    registered_by_user_id=user_id,
                    **columns,
                )

    _with_engine(database_url, exercise)


def test_payment_links_repository(database_url: str) -> None:
    command.upgrade(_config(database_url), "head")

    async def exercise(engine: AsyncEngine) -> None:
        quote_id, other_quote = uuid4(), uuid4()
        await insert_quotes(engine, [quote_id, other_quote])
        factory = async_sessionmaker(engine, expire_on_commit=False)
        link = _link(quote_id)

        async with factory() as session, session.begin():
            repo = SqlAlchemyPaymentLinkRepository(session)
            await repo.add(link)
            assert await repo.get_by_quote_id(other_quote) is None

        voided_at = datetime(2026, 12, 1, 16, 0, tzinfo=UTC)
        async with factory() as session, session.begin():
            repo = SqlAlchemyPaymentLinkRepository(session)
            loaded = await repo.get_by_quote_id(quote_id, for_update=True)
            assert loaded is not None
            assert loaded.id == link.id
            assert loaded.preference_id == "pref-1"
            assert loaded.checkout_url == link.checkout_url
            assert loaded.expires_at == link.expires_at
            assert loaded.status is PaymentLinkStatus.ACTIVE
            loaded.void(voided_at)
            await repo.save(loaded)

        async with factory() as session:
            reloaded = await SqlAlchemyPaymentLinkRepository(session).get_by_quote_id(quote_id)
            assert reloaded is not None
            assert reloaded.status is PaymentLinkStatus.VOIDED
            assert reloaded.voided_at == voided_at

        # D1: un link por cotización; y cada preferencia pertenece a una sola cotización.
        for duplicate in (_link(quote_id, "pref-2"), _link(other_quote, "pref-1")):
            async with factory() as session:
                with pytest.raises(IntegrityError):
                    async with session.begin():
                        await SqlAlchemyPaymentLinkRepository(session).add(duplicate)

        async with factory() as session:
            with pytest.raises(Exception, match="no encontrado"):
                await SqlAlchemyPaymentLinkRepository(session).save(_link(other_quote, "pref-9"))

        # Un link anulado exige voided_at y viceversa; el estado está acotado.
        for status, voided in (("VOIDED", None), ("ACTIVE", voided_at), ("EXPIRED", None)):
            with pytest.raises(IntegrityError):
                async with engine.begin() as connection:
                    await connection.execute(
                        text(
                            "INSERT INTO quote_payment_links (quote_id, preference_id, "
                            "checkout_url, expires_at, status, voided_at) VALUES (:quote_id, "
                            ":preference_id, 'https://x', now(), :status, :voided_at)"
                        ),
                        {
                            "quote_id": other_quote,
                            "preference_id": f"raw-{status}",
                            "status": status,
                            "voided_at": voided,
                        },
                    )

    _with_engine(database_url, exercise)


def test_list_pollable_includes_voided_links_within_the_margin(database_url: str) -> None:
    """Punto 1 del PR #64: Mercado Pago puede cobrar un link anulado antes de aplicar su
    vencimiento, así que la consulta periódica también recorre los ``VOIDED`` hasta
    ``expires_at`` + margen, siempre que la cotización siga en ``PAYMENT_STARTED`` o ``EXPIRED``.
    """
    command.upgrade(_config(database_url), "head")
    now = datetime(2026, 12, 1, 18, 0, tzinfo=UTC)
    grace = timedelta(minutes=5)
    # (estado del link, vencimiento respecto de now, estado de la cotización, ¿se consulta?)
    cases = {
        "active-open": (PaymentLinkStatus.ACTIVE, timedelta(hours=1), "PAYMENT_STARTED", True),
        "voided-open": (PaymentLinkStatus.VOIDED, timedelta(hours=1), "PAYMENT_STARTED", True),
        "voided-margin": (PaymentLinkStatus.VOIDED, -timedelta(minutes=2), "PAYMENT_STARTED", True),
        "voided-expired": (PaymentLinkStatus.VOIDED, -timedelta(minutes=2), "EXPIRED", True),
        "voided-late": (PaymentLinkStatus.VOIDED, -timedelta(minutes=10), "PAYMENT_STARTED", False),
        "active-late": (PaymentLinkStatus.ACTIVE, -timedelta(minutes=10), "PAYMENT_STARTED", False),
        "voided-converted": (PaymentLinkStatus.VOIDED, timedelta(hours=1), "CONVERTED", False),
        "voided-cancelled": (PaymentLinkStatus.VOIDED, timedelta(hours=1), "CANCELLED", False),
    }

    async def exercise(engine: AsyncEngine) -> None:
        quote_ids = {name: uuid4() for name in cases}
        await insert_quotes(engine, quote_ids.values())
        links: dict[str, PaymentLink] = {}
        async with engine.begin() as connection:
            for name, (_, _, quote_status, _) in cases.items():
                await connection.execute(
                    text("UPDATE quotes SET status = :status WHERE id = :id"),
                    {"status": quote_status, "id": quote_ids[name]},
                )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session, session.begin():
            repo = SqlAlchemyPaymentLinkRepository(session)
            for name, (status, offset, _, _) in cases.items():
                link = _link(quote_ids[name], f"pref-{name}")
                link.expires_at = now + offset
                if status is PaymentLinkStatus.VOIDED:
                    link.void(now - timedelta(hours=1))
                await repo.add(link)
                links[name] = link

        async with factory() as session:
            repo = SqlAlchemyPaymentLinkRepository(session)
            pollable = await repo.list_pollable(now=now, grace=grace, limit=50)
            expected = {links[name].id for name, case in cases.items() if case[3]}
            assert {link.id for link in pollable} == expected
            by_id = {link.id: link for link in pollable}
            assert by_id[links["voided-margin"].id].status is PaymentLinkStatus.VOIDED

            # La paginación del cron también excluye los VOIDED ya consultados en el ciclo.
            rest = await repo.list_pollable(
                now=now, grace=grace, limit=50, exclude=[links["voided-margin"].id]
            )
            assert {link.id for link in rest} == expected - {links["voided-margin"].id}

    _with_engine(database_url, exercise)


def test_orm_metadata_matches_migrated_schema(database_url: str) -> None:
    command.upgrade(_config(database_url), "head")

    def in_scope(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
        table = obj if type_ == "table" else getattr(obj, "table", None)
        return getattr(table, "name", name) in {"payments", "quote_payment_links"}

    async def differences(engine: AsyncEngine) -> list[Any]:
        def diff(connection: Any) -> list[Any]:
            context = MigrationContext.configure(
                connection, opts={"compare_type": True, "include_object": in_scope}
            )
            return list(compare_metadata(context, Base.metadata))

        async with engine.connect() as connection:
            return await connection.run_sync(diff)

    assert _with_engine(database_url, differences) == []


def test_downgrade_refuses_mercado_pago_payments_then_restores_schema(database_url: str) -> None:
    config = _config(database_url)
    command.upgrade(config, "head")
    quote_id = uuid4()

    async def seed(engine: AsyncEngine) -> None:
        await insert_quotes(engine, [quote_id])
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            await SqlAlchemyPaymentRepository(session).save(_mp_payment(quote_id, "888"))

    _with_engine(database_url, seed)
    with pytest.raises(RuntimeError, match="MERCADO_PAGO"):
        command.downgrade(config, "0011_payment_receipt")

    async def clear(engine: AsyncEngine) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("DELETE FROM payments WHERE payment_method = 'MERCADO_PAGO'")
            )

    _with_engine(database_url, clear)
    command.downgrade(config, "0011_payment_receipt")

    async def check_reverted(engine: AsyncEngine) -> None:
        async with engine.connect() as connection:
            assert not await connection.run_sync(
                lambda sync: inspect(sync).has_table("quote_payment_links")
            )
            columns = await connection.run_sync(
                lambda sync: {c["name"]: c for c in inspect(sync).get_columns("payments")}
            )
            assert "mp_payment_id" not in columns
            assert "mp_date_approved" not in columns
            assert "manual_review_reason" not in columns
            assert columns["evidence_path"]["nullable"] is False
            definition = await connection.scalar(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'ck_payments_payment_method'"
                )
            )
            assert "UNSPECIFIED" in definition
            assert "MERCADO_PAGO" not in definition

    _with_engine(database_url, check_reverted)
    command.upgrade(config, "head")


async def _insert_event(engine: AsyncEngine, quote_id: UUID) -> UUID:
    event_id = uuid4()
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO events (id, event_code, quote_id, event_date, start_time, end_time, "
                "address, district, status, total_services_amount, total_mobility_amount, "
                "final_total_amount) VALUES (:id, :code, :quote, '2026-10-15', '21:30', '22:30', "
                "'Lugar', 'Lima', 'AWAITING_SIGNATURE', 100, 0, 100)"
            ),
            {"id": event_id, "code": f"EVT-{event_id.hex[:20]}", "quote": quote_id},
        )
    return event_id


async def _insert_user(engine: AsyncEngine) -> UUID:
    return await insert_user(engine, "ENCARGADO")
