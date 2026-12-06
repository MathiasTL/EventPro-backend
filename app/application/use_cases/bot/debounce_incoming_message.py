"""Caso de uso DebounceIncomingMessage: agrupa los mensajes seguidos de un cliente (E1).

Un cliente suele escribir una idea en varios mensajes cortos. Si el agente respondiera a cada uno,
contestaría a medias y volvería a pedir datos que ya recibió. Este caso de uso se coloca delante de
``HandleIncomingMessage`` (mismo contrato que ``IIncomingMessageHandler``) y entrega al bot un solo
mensaje con todo lo que el cliente escribió durante la ventana.

Reglas:

* Cada mensaje nuevo reinicia una ventana de silencio (``silence_seconds``) y la ventana nunca
  supera ``max_seconds`` desde el primer mensaje del grupo.
* Un mensaje con adjunto cierra la ventana: se entrega de inmediato junto con el texto pendiente.
* Solo aplica al agente (``enabled``); con el motor de menús cada mensaje se responde al instante.
  Las notas privadas y las conversaciones que atiende un encargado nunca se agrupan.
* Un mensaje que llega mientras el bot genera una respuesta forma un grupo nuevo, que se
  responde en el turno siguiente; el turno en curso no se cancela.

Cómo se evitan las carreras: ``flush`` decide y toma el grupo bajo un cerrojo propio de la
conversación (``flush_lock_key``) y llama al bot sin soltarlo. El bot usa su propio cerrojo, así
que nunca se encuentra a sí mismo ocupado, y un segundo ``flush`` mientras dura el turno ve el
cerrojo tomado y se reagenda sin esperar ni perder mensajes. El grupo se toma de forma atómica:
dos ``flush`` simultáneos nunca entregan el mismo mensaje dos veces.
"""

from dataclasses import replace
from datetime import datetime, timedelta
from enum import StrEnum

from app.application.dtos.gateway_event_dto import GatewayEventOutcome, IncomingClientMessage
from app.application.dtos.messaging_dto import ConversationStatus, MessageAttachment
from app.application.ports.output.cache_lock_port import ICacheLockPort
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.incoming_flush_scheduler_port import IIncomingFlushSchedulerPort
from app.application.ports.output.incoming_message_buffer_port import (
    AppendResult,
    IIncomingMessageBufferPort,
    MessageGroup,
)
from app.application.use_cases.bot.payment_receipt import has_attachments
from app.application.use_cases.messaging.process_gateway_event import IIncomingMessageHandler
from app.core.logging import get_logger

# Espera antes de reintentar cuando hay un turno en curso: corta frente a un turno de varios
# segundos y no llena la cola si el turno se alarga.
BUSY_RETRY_SECONDS = 2.0
# Igual al tiempo máximo del trabajo de arq: si el trabajo muere, el cerrojo vence con él.
FLUSH_LOCK_TTL_SECONDS = 60


class FlushOutcome(StrEnum):
    EMPTY = "EMPTY"
    WINDOW_OPEN = "WINDOW_OPEN"
    BUSY = "BUSY"
    FLUSHED = "FLUSHED"


def flush_lock_key(conversation_id: int) -> str:
    return f"eventpro:bot:debounce-flush:{conversation_id}"


def merge_messages(messages: list[IncomingClientMessage]) -> IncomingClientMessage:
    """Un solo mensaje con los textos en orden de llegada y los adjuntos de todos.

    El resto de campos (identificador, estado, instantánea, detalles) son los del último, que es
    el que el bot usa para detectar duplicados.
    """

    if len(messages) == 1:
        return messages[0]
    last = messages[-1]
    texts = [text for message in messages if (text := message.content.strip())]
    attachments: list[MessageAttachment] = [
        attachment for message in messages for attachment in message.details.attachments
    ]
    return replace(
        last,
        content="\n".join(texts),
        details=replace(last.details, attachments=tuple(attachments)),
    )


class DebounceIncomingMessage:
    def __init__(
        self,
        *,
        handler: IIncomingMessageHandler,
        buffer: IIncomingMessageBufferPort,
        scheduler: IIncomingFlushSchedulerPort,
        lock: ICacheLockPort,
        clock: IClockPort,
        enabled: bool,
        silence_seconds: float,
        max_seconds: float,
    ) -> None:
        if silence_seconds <= 0 or max_seconds < silence_seconds:
            raise ValueError("Se exige 0 < silence_seconds <= max_seconds")
        self._handler = handler
        self._buffer = buffer
        self._scheduler = scheduler
        self._lock = lock
        self._clock = clock
        self._enabled = enabled
        self._silence = timedelta(seconds=silence_seconds)
        self._max = timedelta(seconds=max_seconds)

    async def execute(self, message: IncomingClientMessage) -> GatewayEventOutcome:
        """``APPLIED`` si el mensaje quedó a la espera (o se entregó), ``IGNORED`` si ya estaba."""

        if not self._enabled or message.is_private:
            return await self._handler.execute(message)
        if message.conversation_status is not ConversationStatus.BOT:
            return await self._handler.execute(message)
        result = await self._buffer.append(message, received_at=self._clock.utcnow())
        conversation_id = message.conversation_id
        # Con adjunto la ventana se cierra ya: no hay motivo para esperar más mensajes.
        delay = 0.0 if has_attachments(message) else self._silence.total_seconds()
        job_key = f"msg:{message.external_message_id}"
        if result is AppendResult.DUPLICATE:
            get_logger("bot_debounce").info("debounce_duplicate", conversation_id=conversation_id)
            # Puede ser el reintento de un evento cuyo agendado falló tras guardar el mensaje:
            # se repiten las claves (arq deduplica las que siguen en cola) para no dejarlo varado.
            await self._scheduler.schedule(conversation_id, defer_seconds=delay, job_key=job_key)
            await self._reschedule_cap(conversation_id)
            return GatewayEventOutcome.IGNORED
        await self._scheduler.schedule(conversation_id, defer_seconds=delay, job_key=job_key)
        if result is AppendResult.OPENED_GROUP:
            await self._scheduler.schedule(
                conversation_id,
                defer_seconds=self._max.total_seconds(),
                job_key=f"cap:{message.external_message_id}",
            )
        return GatewayEventOutcome.APPLIED

    async def _reschedule_cap(self, conversation_id: int) -> None:
        """Repite el trabajo del tope del grupo pendiente, contado desde su primer mensaje."""

        group = await self._buffer.peek(conversation_id)
        if group is None:
            return
        remaining = group.first_at + self._max - self._clock.utcnow()
        await self._scheduler.schedule(
            conversation_id,
            defer_seconds=max(0.0, remaining.total_seconds()),
            job_key=f"cap:{group.entries[0].message.external_message_id}",
        )

    def _closes_at(self, group: MessageGroup) -> datetime | None:
        """Instante en que cierra la ventana, o ``None`` si ya se puede entregar (adjunto)."""

        if group.has_attachments:
            return None
        return min(group.last_at + self._silence, group.first_at + self._max)

    async def _wait_for_window(
        self, conversation_id: int, closes_at: datetime, now: datetime
    ) -> None:
        # Otro trabajo ya agendado suele cubrirlo; este reagendado, con el cierre real, protege ante
        # un trabajo que se ejecute un poco antes de tiempo. La clave lleva también el instante
        # actual para no chocar con el trabajo en ejecución, que pudo agendarse con el mismo cierre.
        await self._scheduler.schedule(
            conversation_id,
            defer_seconds=(closes_at - now).total_seconds(),
            job_key=f"due:{_millis(closes_at)}:{_millis(now)}",
        )

    async def flush(self, conversation_id: int) -> FlushOutcome:
        """Entrega el grupo al bot si su ventana ya cerró; si no, no hace nada o se reagenda."""

        log = get_logger("bot_debounce")
        group = await self._buffer.peek(conversation_id)
        if group is None:
            return FlushOutcome.EMPTY
        now = self._clock.utcnow()
        closes_at = self._closes_at(group)
        if closes_at is not None and now < closes_at:
            await self._wait_for_window(conversation_id, closes_at, now)
            return FlushOutcome.WINDOW_OPEN
        key = flush_lock_key(conversation_id)
        if not await self._lock.acquire(key, ttl_seconds=FLUSH_LOCK_TTL_SECONDS):
            log.info("debounce_turn_in_progress", conversation_id=conversation_id)
            await self._scheduler.schedule(
                conversation_id,
                defer_seconds=BUSY_RETRY_SECONDS,
                job_key=f"busy:{_millis(now)}",
            )
            return FlushOutcome.BUSY
        try:
            # Con el cerrojo tomado se vuelve a decidir: un mensaje pudo llegar entre la primera
            # lectura y el cerrojo, y su ventana sigue abierta.
            group = await self._buffer.peek(conversation_id)
            if group is None:
                return FlushOutcome.EMPTY
            now = self._clock.utcnow()
            closes_at = self._closes_at(group)
            if closes_at is not None and now < closes_at:
                await self._wait_for_window(conversation_id, closes_at, now)
                return FlushOutcome.WINDOW_OPEN
            taken = await self._buffer.take(conversation_id)
            if taken is None:
                return FlushOutcome.EMPTY
            log.info("debounce_flush", conversation_id=conversation_id, messages=len(taken.entries))
            await self._handler.execute(merge_messages(taken.messages))
            return FlushOutcome.FLUSHED
        finally:
            await self._lock.release(key)


def _millis(instant: datetime) -> int:
    return int(instant.timestamp() * 1000)
