"""DebounceIncomingMessage: agrupa los mensajes seguidos de un cliente en un solo turno del bot."""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.application.dtos.gateway_event_dto import (
    ConversationSnapshot,
    GatewayEventOutcome,
    IncomingClientMessage,
    MessageDetails,
)
from app.application.dtos.messaging_dto import (
    ConversationLifecycle,
    ConversationStatus,
    MessageAttachment,
)
from app.application.use_cases.bot.debounce_incoming_message import (
    BUSY_RETRY_SECONDS,
    DebounceIncomingMessage,
    FlushOutcome,
    flush_lock_key,
)
from app.domain.value_objects.phone_number import PhoneNumber
from app.infrastructure.adapters.secondary.cache.in_memory_incoming_message_buffer_adapter import (
    InMemoryIncomingMessageBufferAdapter,
)
from app.infrastructure.adapters.secondary.cache.in_memory_lock_adapter import InMemoryLockAdapter

T0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
CONVERSATION_ID = 77
SILENCE = 4.0
CAP = 12.0


class MutableClock:
    def __init__(self) -> None:
        self.now = T0

    def utcnow(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


class RecordingHandler:
    """Doble de ``HandleIncomingMessage``: guarda lo recibido y puede simular un turno largo."""

    def __init__(self) -> None:
        self.received: list[IncomingClientMessage] = []
        self.during_turn: Callable[[], Awaitable[None]] | None = None

    async def execute(self, message: IncomingClientMessage) -> GatewayEventOutcome:
        self.received.append(message)
        if self.during_turn is not None:
            await self.during_turn()
        return GatewayEventOutcome.APPLIED


class RecordingScheduler:
    def __init__(self) -> None:
        self.calls: list[tuple[int, float, str]] = []

    async def schedule(self, conversation_id: int, *, defer_seconds: float, job_key: str) -> None:
        self.calls.append((conversation_id, defer_seconds, job_key))

    @property
    def defers(self) -> list[float]:
        return [defer for _, defer, _ in self.calls]


class Setup:
    def __init__(self, *, enabled: bool = True) -> None:
        self.clock = MutableClock()
        self.handler = RecordingHandler()
        self.scheduler = RecordingScheduler()
        self.buffer = InMemoryIncomingMessageBufferAdapter()
        self.lock = InMemoryLockAdapter()
        self.debounce = DebounceIncomingMessage(
            handler=self.handler,
            buffer=self.buffer,
            scheduler=self.scheduler,
            lock=self.lock,
            clock=self.clock,
            enabled=enabled,
            silence_seconds=SILENCE,
            max_seconds=CAP,
        )

    async def say(self, text: str, message_id: str, **overrides: object) -> GatewayEventOutcome:
        return await self.debounce.execute(message(text, message_id, **overrides))

    async def flush(self) -> FlushOutcome:
        return await self.debounce.flush(CONVERSATION_ID)


def message(text: str, message_id: str, **overrides: object) -> IncomingClientMessage:
    base = IncomingClientMessage(
        external_message_id=message_id,
        conversation_id=CONVERSATION_ID,
        conversation_status=ConversationStatus.BOT,
        sender_phone=PhoneNumber("+51999999999"),
        content=text,
        snapshot=ConversationSnapshot(lifecycle=ConversationLifecycle.OPEN, unread_count=1),
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


def photo(attachment_id: int = 1) -> MessageDetails:
    return MessageDetails(
        attachments=(MessageAttachment(attachment_id=attachment_id, file_type="image"),)
    )


@pytest.fixture
def setup() -> Setup:
    return Setup()


async def test_with_the_agent_disabled_the_message_goes_straight_to_the_bot() -> None:
    disabled = Setup(enabled=False)

    outcome = await disabled.say("hola", "m1")

    assert outcome is GatewayEventOutcome.APPLIED
    assert [m.content for m in disabled.handler.received] == ["hola"]
    assert disabled.scheduler.calls == []
    assert await disabled.buffer.peek(CONVERSATION_ID) is None


@pytest.mark.parametrize(
    "overrides",
    [{"is_private": True}, {"conversation_status": ConversationStatus.HUMAN}],
)
async def test_messages_the_bot_never_answers_are_not_buffered(
    setup: Setup, overrides: dict[str, object]
) -> None:
    await setup.say("nota", "m1", **overrides)

    assert len(setup.handler.received) == 1
    assert setup.scheduler.calls == []


async def test_a_single_message_is_held_until_the_window_closes_and_then_delivered_once(
    setup: Setup,
) -> None:
    await setup.say("hola", "m1")

    assert setup.handler.received == []
    assert setup.scheduler.calls[0][:2] == (CONVERSATION_ID, SILENCE)

    setup.clock.advance(SILENCE)
    assert await setup.flush() is FlushOutcome.FLUSHED

    assert [m.content for m in setup.handler.received] == ["hola"]
    assert setup.handler.received[0].external_message_id == "m1"
    assert await setup.flush() is FlushOutcome.EMPTY
    assert len(setup.handler.received) == 1


async def test_a_burst_of_three_is_merged_into_one_call_in_arrival_order(setup: Setup) -> None:
    await setup.say("Quiero cotizar", "m1")
    setup.clock.advance(1)
    await setup.say("", "m2")
    setup.clock.advance(1)
    await setup.say("para el sábado", "m3", snapshot=None)
    setup.clock.advance(SILENCE)

    assert await setup.flush() is FlushOutcome.FLUSHED

    (merged,) = setup.handler.received
    assert merged.content == "Quiero cotizar\npara el sábado"
    assert merged.external_message_id == "m3"
    assert merged.snapshot is None
    assert merged.conversation_id == CONVERSATION_ID


async def test_a_late_job_does_nothing_while_the_window_is_still_open(setup: Setup) -> None:
    await setup.say("uno", "m1")
    setup.clock.advance(3)
    await setup.say("dos", "m2")
    setup.clock.advance(1)  # t=4: el trabajo de m1 vence, pero m2 reinició la ventana (hasta t=7)

    assert await setup.flush() is FlushOutcome.WINDOW_OPEN
    assert setup.handler.received == []
    # Queda agendada la revisión del cierre real (3 s) para no depender de otro trabajo.
    assert setup.scheduler.calls[-1][1] == pytest.approx(3.0)

    setup.clock.advance(3)
    assert await setup.flush() is FlushOutcome.FLUSHED
    assert [m.content for m in setup.handler.received] == ["uno\ndos"]


async def test_the_cap_flushes_even_if_the_client_keeps_writing(setup: Setup) -> None:
    await setup.say("a", "m0")
    for index in range(1, 4):
        setup.clock.advance(3)
        await setup.say("b", f"m{index}")
    # primero en t=0, último en t=9: silencio vence en t=13, tope en t=12.
    setup.clock.advance(2.9)
    assert await setup.flush() is FlushOutcome.WINDOW_OPEN
    setup.clock.advance(0.1)
    assert await setup.flush() is FlushOutcome.FLUSHED


async def test_the_first_message_of_a_group_also_schedules_the_cap(setup: Setup) -> None:
    await setup.say("a", "m1")
    await setup.say("b", "m2")

    defers = setup.scheduler.defers
    assert defers == [SILENCE, CAP, SILENCE]
    keys = [key for _, _, key in setup.scheduler.calls]
    assert len(set(keys)) == len(keys)


async def test_an_attachment_closes_the_window_and_travels_with_the_pending_text(
    setup: Setup,
) -> None:
    await setup.say("este es el comprobante", "m1")
    await setup.say("", "m2", details=photo(9))

    assert setup.scheduler.defers[-1] == 0
    assert await setup.flush() is FlushOutcome.FLUSHED

    (merged,) = setup.handler.received
    assert merged.content == "este es el comprobante"
    assert [a.attachment_id for a in merged.details.attachments] == [9]
    assert merged.external_message_id == "m2"


async def test_attachments_of_the_whole_group_are_unioned(setup: Setup) -> None:
    await setup.say("", "m1", details=photo(1))
    await setup.say("", "m2", details=photo(2))

    assert await setup.flush() is FlushOutcome.FLUSHED

    (merged,) = setup.handler.received
    assert [a.attachment_id for a in merged.details.attachments] == [1, 2]


async def test_a_duplicate_message_id_is_ignored(setup: Setup) -> None:
    await setup.say("hola", "m1")
    outcome = await setup.say("hola", "m1")

    assert outcome is GatewayEventOutcome.IGNORED
    # El duplicado repite las mismas claves (arq las deduplica): no inventa trabajos nuevos.
    assert {key for _, _, key in setup.scheduler.calls} == {"msg:m1", "cap:m1"}
    setup.clock.advance(SILENCE)
    await setup.flush()
    assert [m.content for m in setup.handler.received] == ["hola"]


async def test_a_busy_turn_reschedules_the_flush_without_losing_messages(setup: Setup) -> None:
    await setup.say("hola", "m1")
    setup.clock.advance(SILENCE)
    assert await setup.lock.acquire(flush_lock_key(CONVERSATION_ID), ttl_seconds=60)

    assert await setup.flush() is FlushOutcome.BUSY

    assert setup.scheduler.calls[-1][1] == BUSY_RETRY_SECONDS
    assert setup.handler.received == []
    await setup.lock.release(flush_lock_key(CONVERSATION_ID))
    assert await setup.flush() is FlushOutcome.FLUSHED
    assert [m.content for m in setup.handler.received] == ["hola"]


async def test_a_message_during_the_turn_forms_a_new_group_answered_afterwards(
    setup: Setup,
) -> None:
    await setup.say("primero", "m1")
    setup.clock.advance(SILENCE)
    during_turn: list[FlushOutcome] = []

    async def client_writes_while_the_bot_answers() -> None:
        setup.clock.advance(2)
        await setup.say("segundo", "m2")
        setup.clock.advance(SILENCE)
        during_turn.append(await setup.flush())

    setup.handler.during_turn = client_writes_while_the_bot_answers

    assert await setup.flush() is FlushOutcome.FLUSHED

    assert during_turn == [FlushOutcome.BUSY]
    assert [m.content for m in setup.handler.received] == ["primero"]
    setup.handler.during_turn = None
    assert await setup.flush() is FlushOutcome.FLUSHED
    assert [m.content for m in setup.handler.received] == ["primero", "segundo"]


async def test_the_flush_lock_is_released_even_if_the_bot_fails(setup: Setup) -> None:
    await setup.say("hola", "m1")
    setup.clock.advance(SILENCE)

    async def boom() -> None:
        raise RuntimeError("bot caído")

    setup.handler.during_turn = boom
    with pytest.raises(RuntimeError):
        await setup.flush()

    assert not setup.lock.is_locked(flush_lock_key(CONVERSATION_ID))


async def test_an_empty_buffer_is_a_no_op(setup: Setup) -> None:
    assert await setup.flush() is FlushOutcome.EMPTY
    assert setup.handler.received == []
    assert setup.scheduler.calls == []


async def test_a_retry_after_a_failed_schedule_schedules_the_flush_for_the_buffered_message(
    setup: Setup,
) -> None:
    class FailsOnce(RecordingScheduler):
        failed = False

        async def schedule(
            self, conversation_id: int, *, defer_seconds: float, job_key: str
        ) -> None:
            if not self.failed:
                self.failed = True
                raise ConnectionError("redis caído")
            await super().schedule(conversation_id, defer_seconds=defer_seconds, job_key=job_key)

    flaky = FailsOnce()
    setup.debounce._scheduler = flaky
    with pytest.raises(ConnectionError):
        await setup.say("hola", "m1")
    setup.clock.advance(1)

    # El trabajo de la pasarela se reintenta: el mensaje ya está en el buffer.
    outcome = await setup.say("hola", "m1")

    assert outcome is GatewayEventOutcome.IGNORED
    assert {key for _, _, key in flaky.calls} == {"msg:m1", "cap:m1"}
    cap = next(defer for _, defer, key in flaky.calls if key == "cap:m1")
    assert cap == pytest.approx(CAP - 1)  # el tope sigue contado desde el primer mensaje
    setup.clock.advance(SILENCE)
    assert await setup.flush() is FlushOutcome.FLUSHED
    assert [m.content for m in setup.handler.received] == ["hola"]


async def test_a_message_that_arrives_between_the_peek_and_the_lock_does_not_close_early(
    setup: Setup,
) -> None:
    class ArrivesAfterFirstPeek(InMemoryIncomingMessageBufferAdapter):
        injected = False

        async def peek(self, conversation_id: int):  # type: ignore[no-untyped-def]
            group = await super().peek(conversation_id)
            if not self.injected:
                self.injected = True
                await self.append(message("segundo", "m2"), received_at=setup.clock.utcnow())
            return group

    racing = ArrivesAfterFirstPeek()
    setup.debounce._buffer = racing
    await setup.say("primero", "m1")
    setup.clock.advance(SILENCE)  # la ventana de m1 cerró; m2 llega justo ahora

    assert await setup.flush() is FlushOutcome.WINDOW_OPEN

    assert setup.handler.received == []
    assert not setup.lock.is_locked(flush_lock_key(CONVERSATION_ID))
    setup.clock.advance(SILENCE)
    assert await setup.flush() is FlushOutcome.FLUSHED
    assert [m.content for m in setup.handler.received] == ["primero\nsegundo"]


async def test_each_window_open_reschedule_gets_its_own_job_key(setup: Setup) -> None:
    await setup.say("uno", "m1")
    setup.clock.advance(3)
    await setup.say("dos", "m2")  # la ventana cierra en t=7
    setup.clock.advance(1)
    await setup.flush()
    setup.clock.advance(0.001)
    await setup.flush()

    due_keys = [key for _, _, key in setup.scheduler.calls if key.startswith("due:")]
    assert len(due_keys) == 2
    assert len(set(due_keys)) == 2
