"""Sesión del bot y avisos de links anulados cuando un pago llega por el webhook o el cron.

El mensaje al pagador ("Pago aprobado", "estamos confirmando tu fecha" o el duplicado) ya quedó
en el outbox en la misma transacción que registró el pago (``ProcessMercadoPagoPayment``). Aquí,
después del commit, solo se deja la sesión en el paso correcto para que el siguiente mensaje del
cliente siga desde ahí:

- ``VERIFIED`` y ``DUPLICATE``: el motor de menús pasa a ``PAYMENT_APPROVED`` y el agente lo
  anota en su historial.
- ``MANUAL_REVIEW``: el motor de menús pasa a ``PAYMENT_IN_REVIEW``; el bot no deriva (4.5).
- Links anulados por conflicto (4.4): el aviso de que el horario ya no está, con opciones.
- Comprobante rechazado (§4.3.6): la sesión vuelve a esperar el pago (``AWAITING_PAYMENT`` si el
  link sigue vigente, ``PAID`` si no) para pagar de nuevo o enviar otro comprobante. El mensaje al
  cliente lo encola el rechazo en su propia transacción.

Con ``PAYMENT_ATTENTION_HANDOFF`` en true, un pago que necesita al encargado (en revisión por
sobrecupo, conflicto o discrepancia, duplicado, o aprobado sin contrato) deriva la conversación
en lugar de mover la sesión: se olvida la sesión, la conversación pasa a una persona en Chatwoot
y se registra la derivación (``PAYMENT_RECEIPT``, con la nota del motivo). El cliente ya recibió
su mensaje por el outbox, así que no se le envía otro.

Si este paso se pierde (el trabajo se corta después del commit), el siguiente mensaje del
cliente corrige la sesión con el estado guardado del adelanto (``HandleIncomingMessage``). Un
``ALREADY_PROCESSED`` no hace nada. La conversación sale de ``conversation_links.quote_id``
(C10). Toma el cerrojo del turno del bot para no pisar una sesión que se está guardando. Nunca
lanza.
"""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from uuid import UUID

from app.application.dtos.language_model_dto import LlmMessage, LlmRole
from app.application.dtos.messaging_dto import ConversationStatus
from app.application.dtos.payment_attention_dto import (
    PaymentAttentionReason,
    attention_for_review,
)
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

# Estado del pago y nota del historial del agente según el resultado del procesamiento.
_SESSION_CHANGES = {
    ProcessStatus.VERIFIED: (payments.PaymentState.APPROVED, texts.PAYMENT_APPROVED),
    ProcessStatus.DUPLICATE: (payments.PaymentState.APPROVED, texts.PAYMENT_DUPLICATE),
    ProcessStatus.MANUAL_REVIEW: (payments.PaymentState.IN_REVIEW, texts.PAYMENT_CONFIRMING),
}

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
        lock: ICacheLockPort | None = None,
        messaging: IMessagingPort | None = None,
        handoffs: BotHandoffRecorder | None = None,
        payment_handoff: bool = False,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._sessions = sessions
        self._lock = lock
        self._messaging = messaging
        self._handoffs = handoffs
        # PAYMENT_ATTENTION_HANDOFF: un pago que necesita al encargado deriva la conversación.
        self._payment_handoff = payment_handoff and messaging is not None

    async def notify_outcome(self, outcome: ProcessOutcome) -> None:
        # Solo lo que este procesamiento registró (con su pago guardado) mueve la sesión.
        if outcome.quote_id is not None and outcome.payment_id is not None:
            action = self._handoff if self._needs_handoff(outcome) else self._payer_notice
            await self._safely(outcome.quote_id, action, outcome)
        await self.notify_voided_links(outcome.voided_quote_ids)

    def _needs_handoff(self, outcome: ProcessOutcome) -> bool:
        return self._payment_handoff and _attention_reason(outcome) is not None

    async def notify_voided_links(self, quote_ids: Sequence[UUID]) -> None:
        for quote_id in quote_ids:
            await self._safely(quote_id, self._voided_notice, None)

    async def notify_receipt_rejected(
        self, quote_id: UUID, *, link_active: bool, note: str
    ) -> None:
        async def reopen(target: _Target, quote: UUID, outcome: ProcessOutcome | None) -> None:
            await self._reopen_payment(target, quote, link_active=link_active, note=note)

        await self._safely(quote_id, reopen, None)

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
        change = _SESSION_CHANGES.get(outcome.status)
        if change is None:
            return
        state, note = change
        stored = await self._sessions.get(target.conversation_id)
        updated = payments.apply_payment_state(stored, quote_id, state, note=note)
        if updated is not None:
            await self._sessions.save(target.conversation_id, updated)
        get_logger("bot").info(
            "payment_session_updated",
            conversation_id=target.conversation_id,
            outcome=outcome.status,
            changed=updated is not None,
        )

    async def _handoff(
        self, target: _Target, quote_id: UUID, outcome: ProcessOutcome | None
    ) -> None:
        """Deriva a un encargado como en develop; el mensaje al cliente ya salió por el outbox."""

        assert outcome is not None and self._messaging is not None
        reason = _attention_reason(outcome)
        assert reason is not None
        stored = await self._sessions.get(target.conversation_id)
        summary = receipt_summary(stored_session_summary(stored), payments.attention_note(reason))
        await self._sessions.clear(target.conversation_id)
        log = get_logger("bot").bind(conversation_id=target.conversation_id, reason=reason)
        try:
            await self._messaging.set_conversation_status(
                target.conversation_id, ConversationStatus.HUMAN
            )
        except Exception as error:
            # Como en el turno del bot: sin el cambio en Chatwoot no se registra la derivación.
            log.error("payment_handoff_status_failed", error_type=type(error).__name__)
            return
        if self._handoffs is not None:
            await self._handoffs.record(
                target.conversation_id,
                target.phone,
                reason=payments.PAYMENT_HANDOFF_REASON,
                summary=summary,
            )
        log.info("payment_handoff_requested")

    async def _reopen_payment(
        self, target: _Target, quote_id: UUID, *, link_active: bool, note: str
    ) -> None:
        stored = await self._sessions.get(target.conversation_id)
        if stored is None:
            return
        menu = BotSession.from_dict(dict(stored))
        if menu is not None:
            if menu.quote_id != str(quote_id):
                return
            menu.step = BotStep.AWAITING_PAYMENT if link_active else BotStep.PAID
            menu.options, menu.payment_checks, menu.link_voided = [], 0, False
            await self._sessions.save(target.conversation_id, menu.to_dict())
        else:
            agent = AgentSession.from_dict(stored)
            if agent is None or agent.quote_id != str(quote_id):
                return
            agent.payment_state = None
            agent.payment_started = True
            agent.payment_checks = 0
            agent.history = trim_history([*agent.history, LlmMessage(LlmRole.ASSISTANT, note)])
            await self._sessions.save(target.conversation_id, agent.to_dict())
        get_logger("bot").info(
            "payment_receipt_rejected_session_reopened",
            conversation_id=target.conversation_id,
            link_active=link_active,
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
            menu.link_voided = True
            menu.payment_checks = 0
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


def _attention_reason(outcome: ProcessOutcome) -> PaymentAttentionReason | None:
    """Motivo del aviso al encargado para un pago procesado fuera del turno; ``None`` si no hay."""

    if outcome.status is ProcessStatus.MANUAL_REVIEW:
        return attention_for_review(outcome.review_reason)
    if outcome.status is ProcessStatus.DUPLICATE:
        return PaymentAttentionReason.DUPLICATE
    if outcome.status is ProcessStatus.VERIFIED and not outcome.contract_issued:
        return PaymentAttentionReason.CONTRACT_FAILED
    return None
