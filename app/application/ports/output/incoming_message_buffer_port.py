"""Puerto de salida del buffer de mensajes entrantes que espera la ventana de agrupación."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Protocol

from app.application.dtos.gateway_event_dto import IncomingClientMessage


class AppendResult(StrEnum):
    """Qué hizo ``append`` con el mensaje."""

    DUPLICATE = "DUPLICATE"
    OPENED_GROUP = "OPENED_GROUP"
    JOINED_GROUP = "JOINED_GROUP"


@dataclass(frozen=True)
class BufferedMessage:
    message: IncomingClientMessage
    received_at: datetime


@dataclass(frozen=True)
class MessageGroup:
    """Mensajes de una conversación que esperan juntos, en orden de llegada (nunca vacío)."""

    entries: Sequence[BufferedMessage]

    @property
    def messages(self) -> list[IncomingClientMessage]:
        return [entry.message for entry in self.entries]

    @property
    def first_at(self) -> datetime:
        return self.entries[0].received_at

    @property
    def last_at(self) -> datetime:
        return self.entries[-1].received_at

    @property
    def has_attachments(self) -> bool:
        return any(entry.message.details.attachments for entry in self.entries)


class IIncomingMessageBufferPort(Protocol):
    """Grupo pendiente por conversación: se agrega, se consulta y se toma completo."""

    async def append(
        self, message: IncomingClientMessage, *, received_at: datetime
    ) -> AppendResult:
        """Agrega el mensaje al grupo de su conversación (idempotente por ``external_message_id``).

        Un identificador ya visto (aunque su grupo se haya tomado) devuelve ``DUPLICATE`` sin
        cambiar nada. ``OPENED_GROUP`` indica que el grupo estaba vacío.
        """

    async def peek(self, conversation_id: int) -> MessageGroup | None:
        """Grupo pendiente sin quitarlo, o ``None`` si no hay mensajes."""

    async def take(self, conversation_id: int) -> MessageGroup | None:
        """Quita y devuelve todo el grupo pendiente de forma atómica (``None`` si estaba vacío).

        Dos llamadas concurrentes nunca reciben el mismo mensaje.
        """
