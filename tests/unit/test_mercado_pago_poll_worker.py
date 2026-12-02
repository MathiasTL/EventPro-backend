"""Cron ``poll_mercado_pago_payments``, aviso desde el webhook y presupuesto de tiempo (fase 6)."""

from __future__ import annotations

import asyncio
import importlib
import sys
import time
from collections.abc import Iterator
from types import ModuleType

import httpx
import pytest

from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.use_cases.bot import handle_incoming_message
from app.application.use_cases.bot.agent_engine import TURN_BUDGET_SECONDS
from app.application.use_cases.payment.poll_mercado_pago_payments import PollSummary
from app.core.config import Settings, get_settings
from app.domain.exceptions.payment_gateway_exceptions import PaymentGatewayUnavailableError
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_client import (  # noqa: E501
    MercadoPagoClient,
    build_mercado_pago_http_client,
)
from app.infrastructure.adapters.secondary.persistence.database import (
    get_engine,
    get_sessionmaker,
)
from app.infrastructure.di import containers
from tests.application.bot_support import FakeLock

_MODULE = "app.infrastructure.adapters.primary.jobs.worker"


def _reset() -> None:
    for cache in (get_settings, get_engine, get_sessionmaker):
        cache.cache_clear()
    containers.clear_application_caches()
    containers.get_redis_client.cache_clear()
    containers.get_arq_pool.cache_clear()
    sys.modules.pop(_MODULE, None)


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    monkeypatch.setenv("SECRET_KEY", "s" * 40)
    monkeypatch.setenv("REDIS_HOST", "redis-de-prueba")
    _reset()
    yield importlib.import_module(_MODULE)
    _reset()


class _SlowPoller:
    def __init__(self) -> None:
        self.calls = 0
        self.release = asyncio.Event()

    async def execute(self) -> PollSummary:
        self.calls += 1
        await self.release.wait()
        return PollSummary(checked=1, processed=1)


def _ctx(poller: object, shared: FakeLock | None = None) -> dict:
    return {
        "poll_lock": asyncio.Lock(),
        "poll_shared_lock": shared,
        "poll_mercado_pago_payments": poller,
    }


async def test_two_simultaneous_cycles_query_once(worker: ModuleType) -> None:
    poller = _SlowPoller()
    ctx = _ctx(poller)

    first = asyncio.create_task(worker.poll_mercado_pago_payments(ctx))
    await asyncio.sleep(0)
    second = await worker.poll_mercado_pago_payments(ctx)
    poller.release.set()

    assert second is None
    assert await first == {
        "checked": 1,
        "processed": 1,
        "failed": 0,
        "recovered": 0,
        "pending": False,
    }
    assert poller.calls == 1


async def test_another_worker_holding_the_shared_lock_skips_the_cycle(worker: ModuleType) -> None:
    poller = _SlowPoller()
    poller.release.set()
    busy = FakeLock(available=False)
    assert await worker.poll_mercado_pago_payments(_ctx(poller, busy)) is None
    assert poller.calls == 0

    free = FakeLock()
    assert await worker.poll_mercado_pago_payments(_ctx(poller, free)) is not None
    assert free.events == ["acquire", "release"]


async def test_the_shared_lock_is_released_when_the_cycle_fails(worker: ModuleType) -> None:
    class Failing:
        async def execute(self) -> PollSummary:
            raise RuntimeError("db")

    lock = FakeLock()
    with pytest.raises(RuntimeError):
        await worker.poll_mercado_pago_payments(_ctx(Failing(), lock))
    assert lock.events == ["acquire", "release"]


async def test_without_credentials_the_cron_does_nothing(worker: ModuleType) -> None:
    ctx: dict = {}
    await worker.startup(ctx)
    ctx["poll_shared_lock"] = FakeLock()
    assert await worker.poll_mercado_pago_payments(ctx) == {
        "checked": 0,
        "processed": 0,
        "failed": 0,
        "recovered": 0,
        "pending": False,
    }


def test_the_cron_is_registered_every_interval(worker: ModuleType) -> None:
    (job,) = [c for c in worker.WorkerSettings.cron_jobs if c.name == "poll_mercado_pago_payments"]
    assert job.unique is True and job.max_tries == 1
    assert job.timeout_s == worker.POLL_TIMEOUT_SECONDS
    assert job.second == 0


@pytest.mark.parametrize(
    ("interval", "expected"),
    [
        (30, {"second": {0, 30}}),
        (15, {"second": {0, 15, 30, 45}}),
        (60, {"second": 0, "minute": set(range(60))}),
        (300, {"second": 0, "minute": set(range(0, 60, 5))}),
    ],
)
def test_poll_schedule(worker: ModuleType, interval: int, expected: dict) -> None:
    assert worker.poll_schedule(interval) == expected


@pytest.mark.parametrize("interval", [7, 45, 90, 420])
def test_intervals_that_do_not_fit_the_cron_are_rejected(interval: int) -> None:
    with pytest.raises(ValueError, match="MERCADOPAGO_POLL_INTERVAL_SECONDS"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            secret_key="s" * 40,
            mercadopago_poll_interval_seconds=interval,
            mercadopago_expiry_grace_minutes=10,
        )


def test_connect_timeout_cannot_exceed_the_total() -> None:
    with pytest.raises(ValueError, match="CONNECT_TIMEOUT"):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            secret_key="s" * 40,
            mercadopago_timeout_seconds=2,
            mercadopago_connect_timeout_seconds=3,
        )


# --- Webhook: el cliente recibe la respuesta ------------------------------------------------------


class _Notifier:
    def __init__(self) -> None:
        self.outcomes: list[ProcessOutcome] = []

    async def notify_outcome(self, outcome: ProcessOutcome) -> None:
        self.outcomes.append(outcome)


class _Process:
    def __init__(self, status: ProcessStatus) -> None:
        self.status = status

    async def execute(self, mp_payment_id: str) -> ProcessOutcome:
        return ProcessOutcome(self.status, mp_payment_id)


async def test_the_webhook_job_hands_the_outcome_to_the_notifier(worker: ModuleType) -> None:
    notifier = _Notifier()
    ctx = {
        "process_mercado_pago_payment": _Process(ProcessStatus.VERIFIED),
        "payment_notifier": notifier,
        "job_try": 1,
    }
    assert await worker.process_mercado_pago_payment(ctx, "123") == "VERIFIED"
    assert [o.status for o in notifier.outcomes] == [ProcessStatus.VERIFIED]


async def test_startup_wires_the_poller_and_the_notifier(worker: ModuleType) -> None:
    ctx: dict = {}
    await worker.startup(ctx)
    assert ctx["poll_mercado_pago_payments"] is (
        containers.get_poll_mercado_pago_payments_use_case()
    )
    assert ctx["payment_notifier"] is containers.get_payment_notifier()
    assert isinstance(ctx["poll_lock"], asyncio.Lock)


# --- Presupuesto de tiempo (decisión 4) ---------------------------------------------------------


def test_an_agent_turn_with_mercado_pago_fits_the_worker_job(worker: ModuleType) -> None:
    """Peor caso: el modelo agota su presupuesto y queda en curso "ya pagué" con tres llamadas a
    Mercado Pago (buscar, consultar el pago y vencer el link de un rival), más la base de datos y
    el contrato (margen de 10 s)."""

    settings = get_settings()
    worst_turn = TURN_BUDGET_SECONDS + 3 * settings.mercadopago_timeout_seconds + 10
    assert worst_turn <= worker.GATEWAY_EVENT_TIMEOUT_SECONDS
    assert handle_incoming_message.LOCK_TTL_SECONDS >= worker.GATEWAY_EVENT_TIMEOUT_SECONDS
    assert settings.mercadopago_timeout_seconds == 6
    assert settings.mercadopago_connect_timeout_seconds == 2


async def test_a_slow_mercado_pago_call_is_cut_at_the_total_timeout() -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={})

    http = build_mercado_pago_http_client(
        timeout_seconds=30, connect_timeout_seconds=30, transport=httpx.MockTransport(slow)
    )
    client = MercadoPagoClient(http, access_token="APP_USR-x", total_timeout_seconds=0.2)

    started = time.monotonic()
    with pytest.raises(PaymentGatewayUnavailableError, match="a tiempo"):
        await client.request("GET", "/v1/payments/1", operation="get_payment")
    assert time.monotonic() - started < 2


def test_the_total_timeout_must_be_positive() -> None:
    with pytest.raises(ValueError, match="total_timeout_seconds"):
        MercadoPagoClient(httpx.AsyncClient(), access_token="x", total_timeout_seconds=0)
