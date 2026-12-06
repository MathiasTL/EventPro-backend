"""ArqIncomingFlushScheduler: argumentos exactos del trabajo, identificador único y espera."""

from typing import Any

import pytest

from app.infrastructure.adapters.secondary.queue.arq_incoming_flush_scheduler import (
    FLUSH_INCOMING_MESSAGES_JOB,
    ArqIncomingFlushScheduler,
)


class FakePool:
    def __init__(self, *, error: Exception | None = None, result: object = object()) -> None:
        self.calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        self._error = error
        self._result = result

    async def enqueue_job(self, *args: Any, **kwargs: Any) -> object:
        self.calls.append((args, kwargs))
        if self._error is not None:
            raise self._error
        return self._result


async def test_the_job_is_enqueued_with_the_conversation_a_per_key_id_and_the_defer() -> None:
    pool = FakePool()

    await ArqIncomingFlushScheduler(pool).schedule(  # type: ignore[arg-type]
        77, defer_seconds=4.0, job_key="msg:wamid.1"
    )

    assert pool.calls == [
        (
            (FLUSH_INCOMING_MESSAGES_JOB, 77),
            {"_job_id": "bot-flush:77:msg:wamid.1", "_defer_by": 4.0},
        )
    ]


async def test_different_keys_of_one_conversation_never_share_a_job_id() -> None:
    pool = FakePool()
    scheduler = ArqIncomingFlushScheduler(pool)  # type: ignore[arg-type]

    await scheduler.schedule(77, defer_seconds=4, job_key="msg:a")
    await scheduler.schedule(77, defer_seconds=12, job_key="cap:a")
    await scheduler.schedule(77, defer_seconds=4, job_key="msg:b")

    job_ids = [kwargs["_job_id"] for _, kwargs in pool.calls]
    assert len(set(job_ids)) == 3


async def test_a_job_already_in_the_queue_is_not_an_error() -> None:
    pool = FakePool(result=None)  # arq devuelve ``None`` si el ``_job_id`` ya está en cola

    await ArqIncomingFlushScheduler(pool).schedule(  # type: ignore[arg-type]
        1, defer_seconds=0, job_key="msg:a"
    )

    assert len(pool.calls) == 1


async def test_a_pool_failure_propagates() -> None:
    pool = FakePool(error=ConnectionError("redis caido"))

    with pytest.raises(ConnectionError):
        await ArqIncomingFlushScheduler(pool).schedule(  # type: ignore[arg-type]
            1, defer_seconds=0, job_key="msg:a"
        )
