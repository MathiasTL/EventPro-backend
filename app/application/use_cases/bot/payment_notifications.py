"""Respuesta al cliente cuando su pago llega por el webhook o la consulta periódica (spec 10).

Envía por el outbox el mismo mensaje que el bot da con "ya pagué" y deja la sesión en el paso
correcto, para que el siguiente mensaje del cliente siga desde ahí:

- ``VERIFIED``: "Pago aprobado"; el motor de menús pasa a ``PAYMENT_APPROVED`` y el agente lo
  anota en su historial.
- ``MANUAL_REVIEW`` y ``DUPLICATE``: el mensaje y la derivación a un encargado.
- Links anulados por conflicto (4.4): el aviso de que el horario ya no está, con opciones.

Solo se avisa cuando el procesamiento registró el pago en esa llamada: un ``ALREADY_PROCESSED``
no envía nada, así que el mismo pago que entra por "ya pagué" y por el cron no se anuncia dos
veces. La conversación sale de ``conversation_links.quote_id`` (C10) y el teléfono, del cliente.
Toma el cerrojo del turno del bot para no pisar una sesión que se está guardando. Nunca lanza.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from app.application.dtos.language_model_dto import LlmMessage, LlmRole
from app.application.dtos.messaging_dto import ConversationStatus
from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.ports.output.bot_unit_of_work_port import BotUnitOfWork
from app.application.ports.output.cache_lock_port import ICacheLockPort
from app.application.ports.output.conversation_session_port import IConversationSessionPort
from app.application.ports.output.messaging_port import IMessagingPort
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot import bot_payments as payments
from app.application.use_cases.bot.agent_session import AgentSession, trim_history
from app.application.use_cases.bot.bot_handoff import (
    BotHandoffRecorder,
    receipt_summary,
    stored_session_summary,
)
from app.application.use_cases.bot.bot_session import BotSession, BotStep, MenuOption
from app.core.logging import get_logger
from app.domain.value_objects.outbox import MessageType
from app.domain.value_objects.phone_number import PhoneNumber

# Mismo cerrojo y duración que el turno del bot (``HandleIncomingMessage``).
LOCK_TTL_SECONDS = 60
LOCK_WAIT_SECONDS = 10.0


@dataclass(frozen=True)
class _Target:
    conversation_id: int
    phone: PhoneNumber


_Action = Callable[[_Target, UUID, ProcessOutcome | None], Awaitable[None]]


class BotPaymentNotifier:
    def __init__(
        self,
        *,
        unit_of_work: BotUnitOfWork,
        sessions: IConversationSessionPort,
        messaging: IMessagingPort,
        handoffs: BotHandoffRecorder | None = None,
        lock: ICacheLockPort | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._sessions = sessions
        self._messaging = messaging
        self._handoffs = handoffs
        self._lock = lock

    async def notify_outcome(self, outcome: ProcessOutcome) -> None:
        if outcome.quote_id is not None:
            await self._safely(outcome.quote_id, self._payer_notice, outcome)
        await self.notify_voided_links(outcome.voided_quote_ids)

    async def notify_voided_links(self, quote_ids: Sequence[UUID]) -> None:
        for quote_id in quote_ids:
            await self._safely(quote_id, self._voided_notice, None)

    async def _safely(
        self, quote_id: UUID, action: _Action, outcome: ProcessOutcome | None
    ) -> None:
        log = get_logger("bot").bind(quote_id=str(quote_id))
        try:
            target = await self._target(quote_id)
            if target is None:
                log.info("payment_notice_skipped", reason="no_conversation")
                return
            key = f"eventpro:bot:lock:{target.conversation_id}"
            locked = self._lock is None or await self._lock.acquire(
                key, ttl_seconds=LOCK_TTL_SECONDS, wait_seconds=LOCK_WAIT_SECONDS
            )
            if not locked:
                log.warning("payment_notice_conversation_busy")
            try:
                await action(target, quote_id, outcome)
            finally:
                if locked and self._lock is not None:
                    await self._lock.release(key)
        except Exception as error:
            log.error("payment_notice_failed", error_type=type(error).__name__)

    async def _target(self, quote_id: UUID) -> _Target | None:
        async with self._unit_of_work() as tx:
            link = await tx.conversation_links.find_by_quote_id(quote_id)
            if link is None or link.client_id is None or tx.clients is None:
                return None
            client = await tx.clients.get_by_id(link.client_id)
        if client is None:
            return None
        return _Target(link.chatwoot_conversation_id, client.phone)

    # --- Avisos ------------------------------------------------------------------------------

    async def _payer_notice(
        self, target: _Target, quote_id: UUID, outcome: ProcessOutcome | None
    ) -> None:
        assert outcome is not None
        if outcome.status is ProcessStatus.VERIFIED:
            await self._send(target, texts.PAYMENT_APPROVED)
            await self._mark_approved(target, quote_id)
        elif outcome.status is ProcessStatus.MANUAL_REVIEW:
            await self._handoff(
                target, texts.PAYMENT_CONFIRMING, "payment_review", payments.PAYMENT_REVIEW_NOTE
            )
        elif outcome.status is ProcessStatus.DUPLICATE:
            await self._handoff(
                target,
                texts.PAYMENT_DUPLICATE_HANDOFF,
                "payment_duplicate",
                payments.PAYMENT_DUPLICATE_NOTE,
            )
        else:
            return
        get_logger("bot").info(
            "payment_notice_sent",
            conversation_id=target.conversation_id,
            outcome=outcome.status,
        )

    async def _voided_notice(
        self, target: _Target, quote_id: UUID, outcome: ProcessOutcome | None
    ) -> None:
        stored = await self._sessions.get(target.conversation_id)
        menu = BotSession.from_dict(dict(stored)) if stored is not None else None
        if menu is not None and menu.quote_id == str(quote_id):
            # El cliente elige otra fecha (se conservan sus datos) o habla con un encargado.
            menu.options = [
                MenuOption("other", texts.OTHER_DATE),
                MenuOption("handoff", texts.TALK_TO_A_PERSON),
            ]
            menu.step = BotStep.ALTERNATIVES
            menu.payment_link_url = menu.payment_link_expires_at = None
            await self._send(
                target, f"{texts.PAYMENT_LINK_VOIDED_OPTIONS}\n\n{texts.menu(menu.options)}"
            )
            await self._sessions.save(target.conversation_id, menu.to_dict())
            return
        await self._send(target, texts.PAYMENT_LINK_VOIDED)
        agent = AgentSession.from_dict(stored) if stored is not None else None
        if agent is not None and agent.quote_id == str(quote_id):
            agent.payment_started = agent.manual_instructions_sent = False
            agent.history = trim_history(
                [*agent.history, LlmMessage(LlmRole.ASSISTANT, texts.PAYMENT_LINK_VOIDED)]
            )
            await self._sessions.save(target.conversation_id, agent.to_dict())
        get_logger("bot").info(
            "payment_link_void_notice_sent", conversation_id=target.conversation_id
        )

    # --- Piezas ---------------------------------------------------------------------------------

    async def _send(self, target: _Target, text: str) -> None:
        async with self._unit_of_work() as tx:
            await tx.enqueue_message.execute(
                recipient=target.phone, message_type=MessageType.TEXT, payload={"body": text}
            )

    async def _mark_approved(self, target: _Target, quote_id: UUID) -> None:
        stored = await self._sessions.get(target.conversation_id)
        if stored is None:
            return
        menu = BotSession.from_dict(dict(stored))
        if menu is not None:
            if menu.quote_id == str(quote_id):
                menu.step, menu.options, menu.payment_checks = BotStep.PAYMENT_APPROVED, [], 0
                await self._sessions.save(target.conversation_id, menu.to_dict())
            return
        agent = AgentSession.from_dict(stored)
        if agent is not None and agent.quote_id == str(quote_id):
            agent.payment_checks = 0
            agent.history = trim_history(
                [*agent.history, LlmMessage(LlmRole.ASSISTANT, texts.PAYMENT_APPROVED)]
            )
            await self._sessions.save(target.conversation_id, agent.to_dict())

    async def _handoff(self, target: _Target, reply: str, reason: str, note: str) -> None:
        """Como la derivación del turno (US-27): aviso, sesión olvidada y conversación al humano."""

        log = get_logger("bot")
        stored = await self._sessions.get(target.conversation_id)
        summary = receipt_summary(stored_session_summary(stored), note)
        await self._send(target, reply)
        await self._sessions.clear(target.conversation_id)
        try:
            await self._messaging.set_conversation_status(
                target.conversation_id, ConversationStatus.HUMAN
            )
        except Exception as error:
            log.error(
                "payment_notice_handoff_status_failed",
                conversation_id=target.conversation_id,
                error_type=type(error).__name__,
            )
            return
        if self._handoffs is not None:
            await self._handoffs.record(
                target.conversation_id, target.phone, reason=reason, summary=summary
            )
