"""Adaptadores de ``IIncomingMessageBufferPort``: Redis (cliente simulado) y memoria.

El cliente simulado de Redis emula los dos scripts Lua por identidad; el comportamiento real
del script se comprueba en ``tests/integration/test_incoming_message_buffer_redis.py``.
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from app.application.dtos.gateway_event_dto import (
    ConversationSnapshot,
    IncomingClientMessage,
    MessageDetails,
)
from app.application.dtos.messaging_dto import (
    ConversationLifecycle,
    ConversationStatus,
    MessageAttachment,
    MessageSender,
)
from app.application.ports.output.incoming_message_buffer_port import (
    AppendResult,
    IIncomingMessageBufferPort,
)
from app.domain.value_objects.outbox import DeliveryStatus
from app.domain.value_objects.phone_number import PhoneNumber
from app.infrastructure.adapters.secondary.cache import incoming_message_codec as codec
from app.infrastructure.adapters.secondary.cache.in_memory_incoming_message_buffer_adapter import (
    InMemoryIncomingMessageBufferAdapter,
)
from app.infrastructure.adapters.secondary.cache.redis_incoming_message_buffer_adapter import (
    APPEND_SCRIPT,
    DEFAULT_TTL_SECONDS,
    KEY_PREFIX,
    TAKE_SCRIPT,
    RedisIncomingMessageBufferAdapter,
)

T0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)


class _FakeRedis:
    """Cliente mínimo: ``eval`` de los dos scripts (emulados), ``lrange`` y registro de TTL."""

    def __init__(self) -> None:
        self.lists: dict[str, list[str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.expirations: dict[str, int] = {}

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        keys, argv = args[:numkeys], args[numkeys:]
        if script == APPEND_SCRIPT:
            seen = self.sets.setdefault(keys[1], set())
            if argv[0] in seen:
                return 0
            seen.add(argv[0])
            self.lists.setdefault(keys[0], []).append(argv[1])
            self.expirations[keys[0]] = self.expirations[keys[1]] = argv[2]
            return len(self.lists[keys[0]])
        if script == TAKE_SCRIPT:
            return [item.encode() for item in self.lists.pop(keys[0], [])]
        raise AssertionError("script inesperado")

    async def lrange(self, key: str, start: int, stop: int) -> list[bytes]:
        return [item.encode() for item in self.lists.get(key, [])]


def _message(message_id: str, content: str = "hola", conversation_id: int = 7) -> Any:
    return IncomingClientMessage(
        external_message_id=message_id,
        conversation_id=conversation_id,
        conversation_status=ConversationStatus.BOT,
        sender_phone=PhoneNumber("+51999999999"),
        content=content,
    )


@pytest.fixture(params=["redis", "memory"])
def buffer(request: pytest.FixtureRequest) -> IIncomingMessageBufferPort:
    if request.param == "redis":
        return RedisIncomingMessageBufferAdapter(_FakeRedis())  # type: ignore[arg-type]
    return InMemoryIncomingMessageBufferAdapter()


async def test_the_first_message_opens_a_group_and_the_next_ones_join_it(
    buffer: IIncomingMessageBufferPort,
) -> None:
    assert await buffer.append(_message("a"), received_at=T0) is AppendResult.OPENED_GROUP
    assert await buffer.append(_message("b"), received_at=T0) is AppendResult.JOINED_GROUP


async def test_a_repeated_id_is_a_duplicate_and_changes_nothing(
    buffer: IIncomingMessageBufferPort,
) -> None:
    await buffer.append(_message("a", "uno"), received_at=T0)

    assert await buffer.append(_message("a", "otro"), received_at=T0) is AppendResult.DUPLICATE

    group = await buffer.peek(7)
    assert group is not None
    assert [m.content for m in group.messages] == ["uno"]


async def test_peek_keeps_arrival_order_and_does_not_remove(
    buffer: IIncomingMessageBufferPort,
) -> None:
    await buffer.append(_message("a", "1"), received_at=T0)
    later = T0 + timedelta(seconds=3)
    await buffer.append(_message("b", "2"), received_at=later)

    group = await buffer.peek(7)

    assert group is not None
    assert [m.content for m in group.messages] == ["1", "2"]
    assert (group.first_at, group.last_at) == (T0, later)
    assert await buffer.peek(7) == group


async def test_take_returns_everything_once_and_empties_the_group(
    buffer: IIncomingMessageBufferPort,
) -> None:
    await buffer.append(_message("a"), received_at=T0)
    await buffer.append(_message("b"), received_at=T0)

    first = await buffer.take(7)
    second = await buffer.take(7)

    assert first is not None
    assert [m.external_message_id for m in first.messages] == ["a", "b"]
    assert second is None
    assert await buffer.peek(7) is None


async def test_an_id_already_taken_is_still_a_duplicate_and_a_new_one_opens_a_group(
    buffer: IIncomingMessageBufferPort,
) -> None:
    await buffer.append(_message("a"), received_at=T0)
    await buffer.take(7)

    assert await buffer.append(_message("a"), received_at=T0) is AppendResult.DUPLICATE
    assert await buffer.append(_message("b"), received_at=T0) is AppendResult.OPENED_GROUP


async def test_conversations_do_not_share_groups(buffer: IIncomingMessageBufferPort) -> None:
    await buffer.append(_message("a", conversation_id=1), received_at=T0)
    await buffer.append(_message("b", conversation_id=2), received_at=T0)

    group = await buffer.take(1)

    assert group is not None
    assert [m.external_message_id for m in group.messages] == ["a"]
    assert await buffer.peek(2) is not None


async def test_an_empty_conversation_has_no_group(buffer: IIncomingMessageBufferPort) -> None:
    assert await buffer.peek(99) is None
    assert await buffer.take(99) is None


async def test_redis_keys_and_ttl_follow_the_documented_layout() -> None:
    client = _FakeRedis()
    adapter = RedisIncomingMessageBufferAdapter(client)  # type: ignore[arg-type]

    await adapter.append(_message("a"), received_at=T0)

    assert set(client.lists) == {f"{KEY_PREFIX}7"}
    assert set(client.sets) == {f"{KEY_PREFIX}7:ids"}
    assert set(client.expirations.values()) == {str(DEFAULT_TTL_SECONDS)}


async def test_an_unreadable_redis_entry_is_dropped_instead_of_blocking_the_conversation() -> None:
    client = _FakeRedis()
    adapter = RedisIncomingMessageBufferAdapter(client)  # type: ignore[arg-type]
    await adapter.append(_message("a", "bueno"), received_at=T0)
    client.lists[f"{KEY_PREFIX}7"].insert(0, "{no es json")

    group = await adapter.take(7)

    assert group is not None
    assert [m.content for m in group.messages] == ["bueno"]


def test_the_ttl_must_be_positive() -> None:
    with pytest.raises(ValueError):
        RedisIncomingMessageBufferAdapter(_FakeRedis(), ttl_seconds=0)  # type: ignore[arg-type]


def test_the_codec_round_trips_a_message_with_every_field() -> None:
    full = replace(
        _message("a", "Hola, ¿qué tal? 🎉"),
        is_private=False,
        snapshot=ConversationSnapshot(
            lifecycle=ConversationLifecycle.PENDING,
            unread_count=2,
            can_reply=True,
            contact_phone=PhoneNumber("+51988888888"),
            contact_name="Ana",
        ),
        details=MessageDetails(
            sent_at=T0,
            sender=MessageSender.CONTACT,
            sender_name="Ana",
            attachments=(
                MessageAttachment(
                    attachment_id=5,
                    file_type="image",
                    content_type="image/png",
                    extension="png",
                    file_size=1024,
                    filename="voucher.png",
                ),
            ),
            delivery_status=DeliveryStatus.DELIVERED,
            error=None,
        ),
    )

    decoded = codec.decode_entry(codec.encode_entry(full, T0))

    assert decoded.message == full
    assert decoded.received_at == T0


def test_the_codec_round_trips_a_message_with_only_the_required_fields() -> None:
    minimal = _message("a")

    assert codec.decode_entry(codec.encode_entry(minimal, T0).encode()).message == minimal
