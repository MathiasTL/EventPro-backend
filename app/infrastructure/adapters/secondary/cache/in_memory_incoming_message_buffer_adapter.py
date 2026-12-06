"""Buffer de mensajes entrantes en memoria: para pruebas y desarrollo sin Redis.

No es distribuido. Cada operación es atómica porque no cede el control al bucle de eventos.
"""

from datetime import datetime

from app.application.dtos.gateway_event_dto import IncomingClientMessage
from app.application.ports.output.incoming_message_buffer_port import (
    AppendResult,
    BufferedMessage,
    MessageGroup,
)


class InMemoryIncomingMessageBufferAdapter:
    """Implementa ``IIncomingMessageBufferPort``."""

    def __init__(self) -> None:
        self._groups: dict[int, list[BufferedMessage]] = {}
        self._seen: set[str] = set()

    async def append(
        self, message: IncomingClientMessage, *, received_at: datetime
    ) -> AppendResult:
        if message.external_message_id in self._seen:
            return AppendResult.DUPLICATE
        self._seen.add(message.external_message_id)
        group = self._groups.setdefault(message.conversation_id, [])
        group.append(BufferedMessage(message, received_at))
        return AppendResult.OPENED_GROUP if len(group) == 1 else AppendResult.JOINED_GROUP

    async def peek(self, conversation_id: int) -> MessageGroup | None:
        group = self._groups.get(conversation_id)
        return MessageGroup(tuple(group)) if group else None

    async def take(self, conversation_id: int) -> MessageGroup | None:
        group = self._groups.pop(conversation_id, None)
        return MessageGroup(tuple(group)) if group else None
