"""Fixtures de integración: PostgreSQL y Redis reales con testcontainers.

``infra`` (sesión) levanta PostgreSQL + Redis, exporta sus variables de entorno y aplica
las migraciones con Alembic. ``database_url`` (módulo) entrega un PostgreSQL efímero a
las pruebas de catálogo (E3), con un contenedor limpio por módulo de prueba.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from testcontainers.community.postgres import PostgresContainer
from testcontainers.community.redis import RedisContainer

from app.core.config import get_settings

ROOT = Path(__file__).resolve().parents[2]


def _forget_cached_infrastructure() -> None:
    """Olvida engine, sesiones, Redis y proveedores creados antes de ``infra``.

    Una prueba anterior (por ejemplo, ``build_bot_transaction``) puede haber dejado en caché
    conexiones al ``DATABASE_URL`` por defecto (``localhost:5432``); sin esto, la primera
    prueba de integración las usaría en lugar de los contenedores. Se sueltan sin cerrarlas:
    pertenecen al loop de otra prueba y este fixture es síncrono.
    """

    from app.infrastructure.adapters.secondary.persistence.database import (
        get_engine,
        get_sessionmaker,
    )
    from app.infrastructure.di.containers import clear_application_caches, get_redis_client

    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    get_redis_client.cache_clear()
    clear_application_caches()


@pytest.fixture(scope="session")
def infra() -> Iterator[None]:
    with (
        PostgresContainer("postgres:16-alpine") as postgres,
        RedisContainer("redis:7-alpine") as redis,
    ):
        connection_url = postgres.get_connection_url()
        os.environ["DATABASE_URL"] = connection_url.replace("+psycopg2", "+asyncpg").replace(
            "postgresql://", "postgresql+asyncpg://"
        )
        os.environ["REDIS_HOST"] = redis.get_container_host_ip()
        os.environ["REDIS_PORT"] = str(redis.get_exposed_port(6379))
        os.environ["REDIS_PASSWORD"] = ""
        os.environ["REDIS_DB"] = "0"

        get_settings.cache_clear()
        _forget_cached_infrastructure()
        subprocess.run(
            [sys.executable, "-m", "alembic", "upgrade", "head"],
            cwd=ROOT,
            check=True,
        )
        yield
        get_settings.cache_clear()


@pytest.fixture(scope="module")
def database_url() -> str:
    """URL asyncpg de un PostgreSQL temporal con Testcontainers."""

    with PostgresContainer("postgres:16-alpine") as postgres:
        raw = postgres.get_connection_url()
        yield raw.replace("+psycopg2", "").replace("postgresql://", "postgresql+asyncpg://")


@pytest.fixture(autouse=True)
def _reset_rate_limit(infra: None, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Aísla el limiter de slowapi (compartido por IP 'testclient' en todo el proceso)."""
    from limits.storage import storage_from_string

    from app.infrastructure.adapters.primary.web.rate_limit import limiter
    from tests.rate_limit_support import bind_storage

    # El módulo puede importarse antes de que infra exporte el puerto aleatorio.
    # Reenlazar el singleton conserva los decoradores y evita tocar el Redis local.
    settings = get_settings()
    bind_storage(
        monkeypatch, storage_from_string(f"redis://{settings.redis_host}:{settings.redis_port}/0")
    )

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture(autouse=True)
async def _dispose_infrastructure() -> AsyncIterator[None]:
    """Libera engine y clientes (Redis, arq, Chatwoot) en el mismo loop del test (loop-affine)."""
    yield
    from app.infrastructure.adapters.secondary.persistence.database import (
        get_engine,
        get_sessionmaker,
    )
    from app.infrastructure.di.containers import (
        clear_application_caches,
        get_arq_pool,
        get_cache_port,
        get_chatwoot_http_client,
        get_redis_client,
        get_repository_health_port,
    )

    if get_engine.cache_info().currsize:
        await get_engine().dispose()
    get_engine.cache_clear()
    get_sessionmaker.cache_clear()
    if get_chatwoot_http_client.cache_info().currsize:
        await get_chatwoot_http_client().aclose()
    if get_arq_pool.cache_info().currsize:
        await get_arq_pool().aclose()
    clear_application_caches()
    if get_redis_client.cache_info().currsize:
        await get_redis_client().aclose()
    get_redis_client.cache_clear()
    get_repository_health_port.cache_clear()
    get_cache_port.cache_clear()
