"""Buffer de mensajes entrantes sobre Redis: una lista por conversación y un conjunto de ids.

``append`` y ``take`` son scripts Lua, por lo que son atómicos entre procesos (api y worker):
el identificador se registra y el mensaje se agrega en un solo paso, y el grupo se lee y se borra
en un solo paso, de modo que dos ``flush`` simultáneos nunca reciben el mismo mensaje.
"""

from collections.abc import Awaitable
from datetime import datetime
from typing import Any, cast

from redis.asyncio import Redis

from app.application.dtos.gateway_event_dto import IncomingClientMessage
from app.application.ports.output.incoming_message_buffer_port import (
    AppendResult,
    BufferedMessage,
    MessageGroup,
)
from app.core.logging import get_logger
from app.domain.exceptions.resource_exceptions import ValidationError
from app.infrastructure.adapters.secondary.cache.incoming_message_codec import (
    decode_entry,
    encode_entry,
)

KEY_PREFIX = "eventpro:bot:debounce:"
# Mucho mayor que el tope de agrupación: solo limpia lo que quedó sin entregar (un worker caído).
# También es el plazo en que un id ya visto se sigue reconociendo como duplicado.
DEFAULT_TTL_SECONDS = 10 * 60

# KEYS: lista, conjunto de ids. ARGV: id, entrada JSON, ttl. Devuelve 0 si el id ya estaba, o el
# tamaño de la lista tras agregar (1 = el grupo estaba vacío).
APPEND_SCRIPT = """
if redis.call('sadd', KEYS[2], ARGV[1]) == 0 then
    return 0
end
local size = redis.call('rpush', KEYS[1], ARGV[2])
redis.call('expire', KEYS[1], ARGV[3])
redis.call('expire', KEYS[2], ARGV[3])
return size
"""

# KEYS: lista. Devuelve todas las entradas y las borra. Los ids se conservan hasta su vencimiento.
TAKE_SCRIPT = """
local entries = redis.call('lrange', KEYS[1], 0, -1)
redis.call('del', KEYS[1])
return entries
"""


class RedisIncomingMessageBufferAdapter:
    """Implementa ``IIncomingMessageBufferPort``."""

    def __init__(self, client: Redis, *, ttl_seconds: int = DEFAULT_TTL_SECONDS) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds debe ser mayor que cero")
        self._client = client
        self._ttl_seconds = ttl_seconds

    async def append(
        self, message: IncomingClientMessage, *, received_at: datetime
    ) -> AppendResult:
        size = await cast(
            "Awaitable[int]",
            self._client.eval(
                APPEND_SCRIPT,
                2,
                _list_key(message.conversation_id),
                _ids_key(message.conversation_id),
                message.external_message_id,
                encode_entry(message, received_at),
                str(self._ttl_seconds),
            ),
        )
        if size == 0:
            return AppendResult.DUPLICATE
        return AppendResult.OPENED_GROUP if size == 1 else AppendResult.JOINED_GROUP

    async def peek(self, conversation_id: int) -> MessageGroup | None:
        raw = await cast(
            "Awaitable[list[Any]]", self._client.lrange(_list_key(conversation_id), 0, -1)
        )
        return _group(conversation_id, raw)

    async def take(self, conversation_id: int) -> MessageGroup | None:
        raw = await cast(
            "Awaitable[list[Any]]",
            self._client.eval(TAKE_SCRIPT, 1, _list_key(conversation_id)),
        )
        return _group(conversation_id, raw)


def _group(conversation_id: int, raw: list[Any]) -> MessageGroup | None:
    entries: list[BufferedMessage] = []
    for item in raw:
        try:
            entries.append(decode_entry(item))
        except (ValueError, KeyError, TypeError, ValidationError):
            # Una entrada ilegible no debe atascar la conversación: se descarta y se registra.
            get_logger("bot_debounce").warning(
                "debounce_entry_unreadable", conversation_id=conversation_id
            )
    return MessageGroup(tuple(entries)) if entries else None


def _list_key(conversation_id: int) -> str:
    return f"{KEY_PREFIX}{conversation_id}"


def _ids_key(conversation_id: int) -> str:
    return f"{KEY_PREFIX}{conversation_id}:ids"
