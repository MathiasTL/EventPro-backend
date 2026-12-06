"""Buffer de agrupación sobre Redis real (Testcontainers): atomicidad de ``append`` y ``take``.

Marcada como ``integration``; correr con ``pytest -m integration``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from redis.asyncio import Redis
from testcontainers.community.redis import RedisContainer

from app.application.dtos.gateway_event_dto import IncomingClientMessage
from app.application.dtos.messaging_dto import ConversationStatus
from app.application.ports.output.incoming_message_buffer_port import AppendResult
from app.domain.value_objects.phone_number import PhoneNumber
from app.infrastructure.adapters.secondary.cache.redis_incoming_message_buffer_adapter import (
    RedisIncomingMessageBufferAdapter,
)

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)


@pytest.fixture(scope="module")
def redis_url() -> Iterator[str]:
    with RedisContainer("redis:7-alpine") as container:
        host = container.get_container_host_ip()
        port = container.get_exposed_port(6379)
        yield f"redis://{host}:{port}/0"


def _message(message_id: str) -> IncomingClientMessage:
    return IncomingClientMessage(
        external_message_id=message_id,
        conversation_id=7,
        conversation_status=ConversationStatus.BOT,
        sender_phone=PhoneNumber("+51999999999"),
        content=f"texto {message_id}",
    )


def test_append_is_idempotent_and_take_is_exclusive_between_concurrent_callers(
    redis_url: str,
) -> None:
    async def _run() -> None:
        client = Redis.from_url(redis_url)
        adapter = RedisIncomingMessageBufferAdapter(client)
        try:
            await client.flushdb()
            results = await asyncio.gather(
                *(adapter.append(_message(f"m{i % 3}"), received_at=NOW) for i in range(9))
            )
            assert results.count(AppendResult.DUPLICATE) == 6
            assert results.count(AppendResult.OPENED_GROUP) == 1

            taken = await asyncio.gather(*(adapter.take(7) for _ in range(5)))
            groups = [group for group in taken if group is not None]
            assert len(groups) == 1
            assert sorted(m.external_message_id for m in groups[0].messages) == ["m0", "m1", "m2"]
            assert await adapter.append(_message("m0"), received_at=NOW) is AppendResult.DUPLICATE
        finally:
            await client.aclose()

    asyncio.run(_run())
