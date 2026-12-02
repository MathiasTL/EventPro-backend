"""Migraciones 0014_single_verified_advance y 0015_link_last_polled_at sobre PostgreSQL 16 real."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from alembic import command
from app.infrastructure.adapters.secondary.persistence.database import build_engine

from ._support import insert_quotes, insert_user

pytestmark = pytest.mark.integration

_ROOT = Path(__file__).resolve().parents[2]
_INDEX = "uq_payments_verified_advance"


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


async def _advance(
    engine: AsyncEngine, quote_id: UUID, status: str, user_id: UUID, concept: str = "ADVANCE"
) -> UUID:
    async with engine.begin() as connection:
        return await connection.scalar(
            text(
                "INSERT INTO payments (quote_id, concept, payment_method, amount, evidence_path, "
                "validation_status, verified_by_user_id) VALUES (:q, :concept, 'YAPE', 10, "
                "'evidence/x.png', :status, :user) RETURNING id"
            ),
            {"q": quote_id, "concept": concept, "status": status, "user": user_id},
        )


async def _index_exists(engine: AsyncEngine) -> bool:
    async with engine.connect() as connection:
        return bool(
            await connection.scalar(
                text("SELECT count(*) FROM pg_indexes WHERE indexname = :name"), {"name": _INDEX}
            )
        )


def test_upgrade_refuses_existing_duplicates_and_downgrade_drops_the_index(
    database_url: str,
) -> None:
    config = _config(database_url)
    command.upgrade(config, "0013_mp_payment_audit_action")
    duplicated, clean = uuid4(), uuid4()
    state: dict[str, Any] = {}

    async def seed(engine: AsyncEngine) -> None:
        await insert_quotes(engine, [duplicated, clean])
        user = await insert_user(engine, "ENCARGADO")
        state["user"] = user
        await _advance(engine, duplicated, "VERIFIED", user)
        state["extra"] = await _advance(engine, duplicated, "VERIFIED", user)
        await _advance(engine, clean, "VERIFIED", user)
        await _advance(engine, clean, "REJECTED", user)

    _with_engine(database_url, seed)
    with pytest.raises(RuntimeError, match=str(duplicated)):
        command.upgrade(config, "0014_single_verified_advance")
    assert not _with_engine(database_url, _index_exists)

    async def resolve(engine: AsyncEngine) -> None:
        async with engine.begin() as connection:
            await connection.execute(
                text("UPDATE payments SET validation_status='REFUND_PENDING' WHERE id=:p"),
                {"p": state["extra"]},
            )

    _with_engine(database_url, resolve)
    command.upgrade(config, "0014_single_verified_advance")

    async def enforced(engine: AsyncEngine) -> None:
        assert await _index_exists(engine)
        with pytest.raises(IntegrityError, match=_INDEX):
            await _advance(engine, clean, "VERIFIED", state["user"])
        # Solo cuenta el adelanto VERIFIED: otros estados conviven.
        await _advance(engine, clean, "PENDING_VERIFICATION", state["user"])
        await _advance(engine, clean, "REFUNDED", state["user"])

    _with_engine(database_url, enforced)
    command.downgrade(config, "0013_mp_payment_audit_action")

    async def reverted(engine: AsyncEngine) -> None:
        assert not await _index_exists(engine)
        await _advance(engine, clean, "VERIFIED", state["user"])
        async with engine.begin() as connection:
            await connection.execute(text("DELETE FROM payments WHERE quote_id=:q"), {"q": clean})

    _with_engine(database_url, reverted)
    command.upgrade(config, "head")
    assert _with_engine(database_url, _index_exists)


def test_index_is_partial_on_verified_advances(database_url: str) -> None:
    """Saldo y extensiones nacen VERIFIED y pueden ser varios: el índice solo mira adelantos."""

    command.upgrade(_config(database_url), "head")

    async def definition(engine: AsyncEngine) -> str:
        async with engine.connect() as connection:
            return str(
                await connection.scalar(
                    text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"),
                    {"name": _INDEX},
                )
            )

    indexdef = _with_engine(database_url, definition)
    assert "UNIQUE" in indexdef and "(quote_id)" in indexdef
    assert "'ADVANCE'" in indexdef and "'VERIFIED'" in indexdef


def test_0015_adds_last_polled_at_and_downgrade_drops_it(database_url: str) -> None:
    """Punto 2 de la revisión del PR #64: última consulta del cron en cada link."""

    async def has_column(engine: AsyncEngine) -> bool:
        async with engine.connect() as connection:
            return bool(
                await connection.scalar(
                    text(
                        "SELECT count(*) FROM information_schema.columns WHERE "
                        "table_name='quote_payment_links' AND column_name='last_polled_at' "
                        "AND is_nullable='YES'"
                    )
                )
            )

    config = _config(database_url)
    command.upgrade(config, "head")
    assert _with_engine(database_url, has_column)
    command.downgrade(config, "0014_single_verified_advance")
    assert not _with_engine(database_url, has_column)
    command.upgrade(config, "head")
    assert _with_engine(database_url, has_column)
