"""Trabajo de arq ``process_mercado_pago_payment``: registro, reintentos y resultado."""

from __future__ import annotations

import importlib
import sys
from collections.abc import Iterator
from types import ModuleType

import pytest
from arq import Retry
from structlog.testing import capture_logs

from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessOutcome,
    ProcessStatus,
)
from app.core.config import get_settings
from app.infrastructure.adapters.secondary.persistence.database import (
    get_engine,
    get_sessionmaker,
)
from app.infrastructure.adapters.secondary.queue.arq_payment_notification_queue import (
    PROCESS_MERCADO_PAGO_PAYMENT_JOB,
    ArqPaymentNotificationQueue,
)
from app.infrastructure.di import containers

_MODULE = "app.infrastructure.adapters.primary.jobs.worker"


def _reset() -> None:
    for cache in (get_settings, get_engine, get_sessionmaker):
        cache.cache_clear()
    containers.clear_application_caches()
    # ``startup`` arma clientes con REDIS_HOST de prueba: no deben quedar para otras pruebas.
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


class _UseCase:
    def __init__(self, status: ProcessStatus) -> None:
        self.status = status
        self.calls: list[str] = []

    async def execute(self, mp_payment_id: str) -> ProcessOutcome:
        self.calls.append(mp_payment_id)
        return ProcessOutcome(self.status, mp_payment_id)


class _Notifier:
    def __init__(self) -> None:
        self.outcomes: list[ProcessOutcome] = []

    async def notify_outcome(self, outcome: ProcessOutcome) -> None:
        self.outcomes.append(outcome)


def test_the_job_is_registered_with_bounded_tries_and_no_kept_result(worker: ModuleType) -> None:
    (job,) = [
        job
        for job in worker.WorkerSettings.functions
        if job.name == PROCESS_MERCADO_PAGO_PAYMENT_JOB
    ]
    assert job.name == "process_mercado_pago_payment"
    assert job.coroutine is worker.process_mercado_pago_payment
    assert job.max_tries == worker.MERCADO_PAGO_PAYMENT_MAX_TRIES == 5
    assert job.keep_result_s == 0
    assert job.timeout_s == 60
    assert "poll_mercado_pago_payments" in {c.name for c in worker.WorkerSettings.cron_jobs}


async def test_startup_wires_the_use_case(worker: ModuleType) -> None:
    ctx: dict = {}
    await worker.startup(ctx)
    assert ctx["process_mercado_pago_payment"] is (
        containers.get_process_mercado_pago_payment_use_case()
    )


@pytest.mark.parametrize(
    "status",
    [
        ProcessStatus.VERIFIED,
        ProcessStatus.MANUAL_REVIEW,
        ProcessStatus.ALREADY_PROCESSED,
        ProcessStatus.NOT_APPROVED,
        ProcessStatus.GATEWAY_DISABLED,
    ],
)
async def test_definitive_outcomes_end_the_job(worker: ModuleType, status: ProcessStatus) -> None:
    use_case = _UseCase(status)
    result = await worker.process_mercado_pago_payment(
        {"process_mercado_pago_payment": use_case, "payment_notifier": _Notifier(), "job_try": 1},
        "123",
    )
    assert result == status.value and use_case.calls == ["123"]


@pytest.mark.parametrize(("job_try", "defer"), [(1, 10), (2, 20), (3, 40), (4, 80)])
async def test_mercado_pago_down_retries_with_backoff(
    worker: ModuleType, job_try: int, defer: int
) -> None:
    ctx = {
        "process_mercado_pago_payment": _UseCase(ProcessStatus.GATEWAY_UNAVAILABLE),
        "payment_notifier": _Notifier(),
        "job_try": job_try,
    }
    with pytest.raises(Retry) as raised:
        await worker.process_mercado_pago_payment(ctx, "123")
    assert raised.value.defer_score == defer * 1000


async def test_the_last_attempt_gives_up_and_logs(worker: ModuleType) -> None:
    ctx = {
        "process_mercado_pago_payment": _UseCase(ProcessStatus.GATEWAY_UNAVAILABLE),
        "payment_notifier": _Notifier(),
        "job_try": 5,
    }
    with capture_logs() as logs:
        result = await worker.process_mercado_pago_payment(ctx, "123")
    assert result == "GATEWAY_UNAVAILABLE"
    assert logs[0]["event"] == "mercado_pago_payment_retries_exhausted"
    assert logs[0]["log_level"] == "error"


class _Pool:
    def __init__(self) -> None:
        self.calls: list[tuple[tuple, dict]] = []

    async def enqueue_job(self, *args: object, **kwargs: object) -> None:
        self.calls.append((args, kwargs))


async def test_the_queue_adapter_enqueues_with_the_payment_job_id() -> None:
    pool = _Pool()
    await ArqPaymentNotificationQueue(pool).enqueue("123")  # type: ignore[arg-type]
    assert pool.calls == [(("process_mercado_pago_payment", "123"), {"_job_id": "mp:123"})]
