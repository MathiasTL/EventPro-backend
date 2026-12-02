"""Caso de uso HandleIncomingMessage: el bot de WhatsApp que guía la cotización (E1).

Responde solo cuando la conversación está en manos del bot (``pending``, RF-01). El motor
principal es el agente conversacional con OpenAI (``ConversationAgent``); si no está configurado,
o si OpenAI falla o agota el tiempo (``bot_llm_fallback``), responde el motor de menús: el cliente
avanza por pasos lineales con menús numerados (US-01 a US-03, US-05); al terminar se crea la
cotización y se encola su resumen en la misma transacción (US-07, spec 08 sección 2.4). Ante
un error de negocio reacciona según la spec 08 sección 2.3, y deriva a un encargado cuando el
cliente lo pide, no se le entiende dos veces seguidas o algo falla (US-27).

No confirma por su cuenta: cada turno abre una unidad de trabajo que confirma al salir sin
error. Los logs llevan identificadores y pasos, nunca el texto del cliente, nombres ni teléfonos.

Con Mercado Pago (spec 10), después del resumen va el link de pago y la sesión espera el pago
(``AWAITING_PAYMENT``): "ya pagué" lo busca en Mercado Pago, "Yape" envía los datos manuales y
una captura sigue el camino del comprobante. Si la cotización venció, se prepara una nueva con
su propio link (4.7); la vencida no se reabre.

Los avisos de pago no derivan (4.5): un comprobante, un pago en revisión, un duplicado o un link
que no se pudo crear publican ``payment.attention_required`` para el encargado y el bot sigue
respondiendo. Solo se deriva si el cliente insiste en que pagó sin que aparezca el pago (US-27)
o pide hablar con un encargado. Si el aviso de un pago no llegó a actualizar la sesión, el
siguiente mensaje la corrige con el estado guardado del adelanto.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, time
from typing import Any
from uuid import UUID

from app.application.dtos.gateway_event_dto import GatewayEventOutcome, IncomingClientMessage
from app.application.dtos.language_model_dto import LlmMessage, LlmRole
from app.application.dtos.messaging_dto import ConversationStatus
from app.application.dtos.payment_attention_dto import PaymentAttention, PaymentAttentionReason
from app.application.dtos.payment_link_dto import PaymentCheckStatus
from app.application.dtos.quote_dto import ClientInput, CreateQuoteInput, QuoteExtraInput
from app.application.ports.output.bot_unit_of_work_port import BotTransaction, BotUnitOfWork
from app.application.ports.output.cache_lock_port import ICacheLockPort
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.conversation_session_port import IConversationSessionPort
from app.application.ports.output.language_model_port import LanguageModelError
from app.application.ports.output.messaging_port import IMessagingPort
from app.application.ports.output.payment_attention_port import IPaymentAttentionPort
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot import bot_payments as payments
from app.application.use_cases.bot.agent_engine import ATTACHMENT_PLACEHOLDER, ConversationAgent
from app.application.use_cases.bot.agent_session import AgentSession, trim_history
from app.application.use_cases.bot.bot_handoff import (
    BotHandoffRecorder,
    agent_summary,
    link_created_quote,
    menu_summary,
    receipt_summary,
    stored_session_summary,
)
from app.application.use_cases.bot.bot_input import (
    NO_WORDS,
    SKIP_WORDS,
    YES_WORDS,
    asks_for_a_person,
    asks_for_manual_payment,
    asks_to_restart,
    normalize,
    parse_date,
    parse_time,
    pick_many,
    pick_option,
    says_already_paid,
)
from app.application.use_cases.bot.bot_session import BotSession, BotStep, MenuOption
from app.application.use_cases.bot.payment_receipt import (
    RECEIPT_HANDOFF_REASON,
    PaymentReceiptHandler,
    ReceiptResult,
    has_attachments,
)
from app.core.logging import get_logger
from app.domain.entities.quote import QuoteSource, QuoteStatus
from app.domain.exceptions.quote_exceptions import (
    AvailabilityRejectedError,
    InvalidQuoteStateError,
    QuoteExpiredError,
    QuoteNotFoundError,
)
from app.domain.exceptions.resource_exceptions import ValidationError
from app.domain.value_objects.outbox import MessageType

# Respuestas seguidas sin entender antes de pasar la conversación a un encargado.
MAX_MISSES = 2
# El cerrojo evita que dos mensajes seguidos del mismo cliente se pisen. Dura lo mismo que el
# trabajo del worker (GATEWAY_EVENT_TIMEOUT_SECONDS): un turno con Mercado Pago no lo supera.
LOCK_TTL_SECONDS = 60
LOCK_WAIT_SECONDS = 10.0
DISTRICTS = ("Lima", "Callao")
_MIN_ADDRESS_LENGTH = 5
_MIN_NAME_LENGTH = 3
_MAX_ADDRESS_LENGTH = 200
_MAX_NAME_LENGTH = 120
_MAX_OBSERVATIONS_LENGTH = 500
_PAY_WORDS = frozenset({"pagar", "pagar adelanto"})


class _NotUnderstood(Exception):
    """La respuesta no corresponde al paso; ``hint`` explica qué se esperaba."""

    def __init__(self, hint: str = "") -> None:
        super().__init__(hint)
        self.hint = hint


class _NoCatalog(Exception):
    """El catálogo no tiene nada que ofrecer: se deriva a un encargado."""


class _HandoffChosen(Exception):
    """El cliente eligió hablar con un encargado en un menú."""


@dataclass(frozen=True)
class _PendingHandoff:
    """Derivación que se ejecuta después de confirmar el turno (el turno sí debe quedar)."""

    reply: str
    reason: str
    note: str


@dataclass
class _Turn:
    tx: BotTransaction
    session: BotSession
    message: IncomingClientMessage
    text: str
    normalized: str
    handoff: _PendingHandoff | None = None
    # Avisos al encargado (4.5) que se publican después de confirmar el turno.
    attention: list[PaymentAttention] = field(default_factory=list)

    def notify_manager(self, reason: PaymentAttentionReason, quote_id: str | UUID | None) -> None:
        self.attention.append(
            PaymentAttention(
                reason=reason,
                quote_id=UUID(str(quote_id)) if quote_id else None,
                conversation_id=self.message.conversation_id,
            )
        )


_Action = Callable[[_Turn], Awaitable[str]]


class HandleIncomingMessage:
    def __init__(
        self,
        *,
        unit_of_work: BotUnitOfWork,
        sessions: IConversationSessionPort,
        messaging: IMessagingPort,
        clock: IClockPort,
        lock: ICacheLockPort | None = None,
        agent: ConversationAgent | None = None,
        handoffs: BotHandoffRecorder | None = None,
        receipts: PaymentReceiptHandler | None = None,
        attention: IPaymentAttentionPort | None = None,
        payment_handoff: bool = False,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._sessions = sessions
        self._messaging = messaging
        self._clock = clock
        self._lock = lock
        self._agent = agent
        self._handoffs = handoffs
        self._receipts = receipts
        self._attention = attention
        # PAYMENT_ATTENTION_HANDOFF: los avisos de pago también derivan a un encargado.
        self._payment_handoff = payment_handoff

    async def execute(self, message: IncomingClientMessage) -> GatewayEventOutcome:
        """``APPLIED`` si el bot respondió; ``IGNORED`` si no le tocaba o ya lo había hecho."""

        log = get_logger("bot")
        if message.is_private or message.conversation_status is not ConversationStatus.BOT:
            log.info(
                "bot_message_skipped",
                conversation_id=message.conversation_id,
                reason="private" if message.is_private else "not_pending",
            )
            return GatewayEventOutcome.IGNORED
        if self._lock is None:
            return await self._handle(message)
        key = f"eventpro:bot:lock:{message.conversation_id}"
        if not await self._lock.acquire(
            key, ttl_seconds=LOCK_TTL_SECONDS, wait_seconds=LOCK_WAIT_SECONDS
        ):
            log.warning("bot_conversation_busy", conversation_id=message.conversation_id)
            return GatewayEventOutcome.IGNORED
        try:
            return await self._handle(message)
        finally:
            await self._lock.release(key)

    async def _handle(self, message: IncomingClientMessage) -> GatewayEventOutcome:
        stored = await self._sessions.get(message.conversation_id)
        if stored is not None and stored.get("last_message_id") == message.external_message_id:
            get_logger("bot").info("bot_message_duplicate", conversation_id=message.conversation_id)
            return GatewayEventOutcome.IGNORED
        stored = await self._reconcile(message.conversation_id, stored)
        text = message.content.strip()
        normalized = normalize(text)
        if asks_for_a_person(normalized):
            await self._handoff(
                message,
                texts.HANDOFF_REQUESTED,
                reason="requested",
                summary=stored_session_summary(stored),
            )
            return GatewayEventOutcome.APPLIED
        if (
            self._receipts is not None
            and has_attachments(message)
            and not asks_to_restart(normalized)
        ):
            awaiting = _awaiting_receipt(stored)
            if awaiting is not None:
                return await self._on_receipt(message, awaiting)
        session = BotSession.from_dict(stored) if stored is not None else None
        # Una conversación que cayó al motor de menús sigue en él hasta que termine o el
        # cliente escriba "menú"; ahí vuelve al agente.
        if self._agent is not None and (session is None or asks_to_restart(normalized)):
            agent_session = AgentSession()
            if session is None and stored is not None:
                agent_session = AgentSession.from_dict(stored) or agent_session
            outcome = await self._run_agent(message, agent_session)
            if outcome is not None:
                return outcome
            # Respaldo: el motor de menús empieza desde el principio para esta conversación.
            return await self._run(message, BotSession(), self._begin, text, normalized)
        if session is None or asks_to_restart(normalized):
            return await self._run(message, BotSession(), self._begin, text, normalized)
        return await self._run(message, session, self._advance, text, normalized)

    async def _on_receipt(
        self, message: IncomingClientMessage, awaiting: "_AwaitingReceipt"
    ) -> GatewayEventOutcome:
        """Comprobante del cliente (ambos motores): lo registra y avisa al encargado (4.5).

        Con ``PAYMENT_ATTENTION_HANDOFF`` el comprobante deriva a un encargado como en develop
        (motivo ``PAYMENT_RECEIPT``); sin la bandera el bot responde y sigue atendiendo. Si no se
        pudo descargar o guardar, nunca dice que quedó registrado y siempre deriva, con una nota
        que explica qué falló. En todos los casos se publica el aviso de pago.
        """

        receipts = self._receipts
        if receipts is None:
            raise RuntimeError("No hay un manejador de comprobantes configurado")
        try:
            result = await receipts.handle(message, awaiting.quote_id)
        except Exception as error:
            get_logger("bot").error(
                "bot_turn_failed",
                conversation_id=message.conversation_id,
                step="receipt",
                error_type=type(error).__name__,
            )
            await self._handoff(
                message, texts.HANDOFF_ERROR, reason="error", summary=awaiting.summary
            )
            return GatewayEventOutcome.APPLIED
        note = result.handoff_note
        if note is None and self._payment_handoff and result.attention is not None:
            note = payments.attention_note(result.attention)
        if note is not None:
            await self._handoff(
                message,
                result.reply,
                reason=RECEIPT_HANDOFF_REASON,
                summary=receipt_summary(awaiting.summary, note),
            )
            await self._notify_receipt(message, awaiting, result)
            return GatewayEventOutcome.APPLIED
        await self._reply_alone(message, result.reply)
        session = _after_receipt(awaiting, result)
        session["last_message_id"] = message.external_message_id
        await self._sessions.save(message.conversation_id, session)
        await self._notify_receipt(message, awaiting, result)
        return GatewayEventOutcome.APPLIED

    async def _notify_receipt(
        self, message: IncomingClientMessage, awaiting: "_AwaitingReceipt", result: ReceiptResult
    ) -> None:
        if result.attention is not None:
            await self._notify_manager(
                PaymentAttention(
                    reason=result.attention,
                    quote_id=awaiting.quote_id,
                    payment_id=result.payment_id,
                    conversation_id=message.conversation_id,
                )
            )

    async def _reconcile(
        self, conversation_id: int, stored: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        """Corrige una sesión que espera un pago ya resuelto (el aviso no llegó a guardarla).

        El mensaje al cliente salió en la transacción del pago; aquí solo se mueve la sesión al
        paso que corresponde, para que el bot no vuelva a ofrecer el link de un pago hecho.
        """

        quote_id = payments.waiting_quote(stored)
        if quote_id is None:
            return stored
        try:
            async with self._unit_of_work() as tx:
                state = await payments.stored_payment_state(tx, quote_id)
        except Exception as error:
            get_logger("bot").warning(
                "bot_payment_state_failed",
                conversation_id=conversation_id,
                error_type=type(error).__name__,
            )
            return stored
        updated = payments.apply_payment_state(stored, quote_id, state) if state else None
        if updated is None:
            return stored
        await self._sessions.save(conversation_id, updated)
        get_logger("bot").info(
            "bot_payment_state_reconciled", conversation_id=conversation_id, state=state
        )
        return updated

    async def _notify_manager(self, attention: PaymentAttention) -> None:
        if self._attention is not None:
            await self._attention.notify(attention)

    async def _run_agent(
        self, message: IncomingClientMessage, session: AgentSession
    ) -> GatewayEventOutcome | None:
        """Turno del agente; ``None`` si el modelo falló sin cambiar nada y toca el respaldo."""

        log = get_logger("bot")
        agent = self._agent
        if agent is None:
            return None
        try:
            result = await agent.run_turn(session, message)
        except LanguageModelError as error:
            log.warning(
                "bot_llm_fallback", conversation_id=message.conversation_id, reason=error.reason
            )
            return None
        except Exception as error:
            log.error(
                "bot_turn_failed",
                conversation_id=message.conversation_id,
                step="agent",
                error_type=type(error).__name__,
            )
            await self._handoff(
                message, texts.HANDOFF_ERROR, reason="error", summary=agent_summary(session)
            )
            return GatewayEventOutcome.APPLIED
        if result.handoff is not None:
            summary = agent_summary(session)
            await self._handoff(
                message,
                result.handoff.reply,
                reason=result.handoff.reason,
                summary=receipt_summary(summary, result.handoff.note)
                if result.handoff.note
                else summary,
            )
            return GatewayEventOutcome.APPLIED
        session.last_message_id = message.external_message_id
        await self._sessions.save(message.conversation_id, session.to_dict())
        return GatewayEventOutcome.APPLIED

    # --- Un turno: ejecuta, responde y guarda --------------------------------------------

    async def _run(
        self,
        message: IncomingClientMessage,
        session: BotSession,
        action: _Action,
        text: str,
        normalized: str,
    ) -> GatewayEventOutcome:
        snapshot = session.to_dict()
        log = get_logger("bot")
        turn: _Turn | None = None
        try:
            async with self._unit_of_work() as tx:
                turn = _Turn(tx, session, message, text, normalized)
                reply = await action(turn)
                if reply:
                    await self._send(tx, message, reply)
        except _NotUnderstood as miss:
            return await self._on_miss(message, snapshot, miss.hint)
        except _HandoffChosen:
            await self._handoff(
                message,
                texts.HANDOFF_REQUESTED,
                reason="chosen",
                summary=menu_summary(_restore(snapshot)),
            )
            return GatewayEventOutcome.APPLIED
        except _NoCatalog:
            await self._handoff(
                message,
                texts.HANDOFF_NO_CATALOG,
                reason="no_catalog",
                summary=menu_summary(_restore(snapshot)),
            )
            return GatewayEventOutcome.APPLIED
        except AvailabilityRejectedError as error:
            restored = _restore(snapshot)
            reply = self._offer_alternatives(restored, error)
        except QuoteExpiredError:
            restored, reply = _restore(snapshot), texts.QUOTE_EXPIRED
        except (InvalidQuoteStateError, QuoteNotFoundError):
            restored, reply = _restore(snapshot), texts.QUOTE_UNAVAILABLE
        except ValidationError:
            restored = _restore(snapshot)
            restored.step, restored.options = BotStep.DATE, []
            reply = f"{texts.INVALID_DATA}\n\n{texts.prompt(restored)}"
        except Exception as error:
            log.error(
                "bot_turn_failed",
                conversation_id=message.conversation_id,
                step=snapshot["step"],
                error_type=type(error).__name__,
            )
            await self._handoff(
                message,
                texts.HANDOFF_ERROR,
                reason="error",
                summary=menu_summary(_restore(snapshot)),
            )
            return GatewayEventOutcome.APPLIED
        else:
            session.misses = 0
            for attention in turn.attention if turn is not None else ():
                await self._notify_manager(attention)
            pending = turn.handoff if turn is not None else None
            if pending is not None:
                await self._handoff(
                    message,
                    pending.reply,
                    reason=pending.reason,
                    summary=receipt_summary(menu_summary(session), pending.note),
                )
                return GatewayEventOutcome.APPLIED
            await self._save(message, session)
            return GatewayEventOutcome.APPLIED
        # Reacción a un error de negocio: el turno se revirtió, la respuesta va en otro.
        restored.misses = 0
        await self._reply_alone(message, reply)
        await self._save(message, restored)
        return GatewayEventOutcome.APPLIED

    async def _on_miss(
        self, message: IncomingClientMessage, snapshot: dict[str, Any], hint: str
    ) -> GatewayEventOutcome:
        session = _restore(snapshot)
        session.misses += 1
        if session.misses >= MAX_MISSES:
            await self._handoff(
                message,
                texts.HANDOFF_NOT_UNDERSTOOD,
                reason="not_understood",
                summary=menu_summary(session),
            )
            return GatewayEventOutcome.APPLIED
        lead = f"{texts.NOT_UNDERSTOOD} {hint}".strip()
        await self._reply_alone(message, f"{lead}\n\n{texts.prompt(session)}")
        await self._save(message, session)
        return GatewayEventOutcome.APPLIED

    async def _handoff(
        self, message: IncomingClientMessage, reply: str, *, reason: str, summary: str | None
    ) -> None:
        """US-27: avisa al cliente, olvida la sesión y deja la conversación a un encargado.

        Solo si Chatwoot aceptó el cambio se registra la derivación y se avisa a la bandeja
        (spec 09, 6.2); ``summary`` se arma antes porque la sesión se borra aquí.
        """

        log = get_logger("bot")
        log.info("bot_handoff", conversation_id=message.conversation_id, reason=reason)
        try:
            await self._reply_alone(message, reply)
        except Exception as error:
            log.error(
                "bot_handoff_reply_failed",
                conversation_id=message.conversation_id,
                error_type=type(error).__name__,
            )
        await self._sessions.clear(message.conversation_id)
        try:
            await self._messaging.set_conversation_status(
                message.conversation_id, ConversationStatus.HUMAN
            )
        except Exception as error:
            log.error(
                "bot_handoff_status_failed",
                conversation_id=message.conversation_id,
                error_type=type(error).__name__,
            )
            return
        if self._handoffs is not None:
            await self._handoffs.record(
                message.conversation_id, message.sender_phone, reason=reason, summary=summary
            )

    async def _send(self, tx: BotTransaction, message: IncomingClientMessage, text: str) -> None:
        await tx.enqueue_message.execute(
            recipient=message.sender_phone,
            message_type=MessageType.TEXT,
            payload={"body": text},
        )

    async def _reply_alone(self, message: IncomingClientMessage, text: str) -> None:
        async with self._unit_of_work() as tx:
            await self._send(tx, message, text)

    async def _save(self, message: IncomingClientMessage, session: BotSession) -> None:
        session.last_message_id = message.external_message_id
        await self._sessions.save(message.conversation_id, session.to_dict())

    # --- Pasos ----------------------------------------------------------------------------

    async def _begin(self, turn: _Turn) -> str:
        """Saludo y menú de categorías, con las que tienen paquetes activos."""

        packages = await turn.tx.catalog.list_packages()
        present = {package.service_category.value for package in packages}
        categories = [key for key in texts.CATEGORY_LABELS if key in present]
        if not categories:
            raise _NoCatalog
        turn.session.step = BotStep.CATEGORY
        turn.session.options = [MenuOption(key, texts.CATEGORY_LABELS[key]) for key in categories]
        return f"{texts.GREETING}\n\n{texts.prompt(turn.session)}"

    async def _advance(self, turn: _Turn) -> str:
        handlers: dict[BotStep, _Action] = {
            BotStep.CATEGORY: self._on_category,
            BotStep.PACKAGE: self._on_package,
            BotStep.THEME: self._on_theme,
            BotStep.EXTRAS: self._on_extras,
            BotStep.DATE: self._on_date,
            BotStep.TIME: self._on_time,
            BotStep.DISTRICT: self._on_district,
            BotStep.ADDRESS: self._on_address,
            BotStep.NAME: self._on_name,
            BotStep.MOBILITY: self._on_mobility,
            BotStep.OBSERVATIONS: self._on_observations,
            BotStep.CONFIRM: self._on_confirm,
            BotStep.ALTERNATIVES: self._on_alternatives,
            BotStep.PAID: self._on_paid,
            BotStep.AWAITING_PAYMENT: self._on_awaiting_payment,
            BotStep.PAYMENT_APPROVED: self._on_payment_approved,
            BotStep.PAYMENT_IN_REVIEW: self._on_payment_in_review,
        }
        return await handlers[turn.session.step](turn)

    async def _on_category(self, turn: _Turn) -> str:
        option = _require(pick_option(turn.normalized, turn.session.options))
        packages = [
            package
            for package in await turn.tx.catalog.list_packages()
            if package.service_category.value == option.key
        ]
        if not packages:
            raise _NoCatalog
        session = turn.session
        session.category = option.key
        session.options = [
            MenuOption(str(package.id), package.name, texts.money(package.base_price))
            for package in packages
        ]
        session.step = BotStep.PACKAGE
        return texts.prompt(session)

    async def _on_package(self, turn: _Turn) -> str:
        option = _require(pick_option(turn.normalized, turn.session.options))
        package = await turn.tx.catalog.get_package(UUID(option.key))
        if package is None:
            raise _NotUnderstood("Ese paquete ya no está disponible.")
        session = turn.session
        session.package_id, session.package_name = option.key, package.name
        themes = [theme for theme in package.compatible_themes if theme.is_active]
        if not themes:
            return await self._ask_extras(turn)
        session.options = [MenuOption(str(theme.id), theme.name) for theme in themes]
        session.step = BotStep.THEME
        return texts.prompt(session)

    async def _on_theme(self, turn: _Turn) -> str:
        option = _require(pick_option(turn.normalized, turn.session.options))
        turn.session.theme_id, turn.session.theme_name = option.key, option.title
        return await self._ask_extras(turn)

    async def _ask_extras(self, turn: _Turn) -> str:
        extras = await turn.tx.catalog.list_extras()
        session = turn.session
        if not extras:
            session.extras = []
            return self._ask_date(session)
        session.options = [
            MenuOption(str(extra.id), extra.name, texts.money(extra.sale_price)) for extra in extras
        ]
        session.step = BotStep.EXTRAS
        return texts.prompt(session)

    async def _on_extras(self, turn: _Turn) -> str:
        session = turn.session
        if turn.normalized in SKIP_WORDS:
            session.extras = []
        else:
            session.extras = _require(pick_many(turn.normalized, session.options))
        return self._ask_date(session)

    def _ask_date(self, session: BotSession) -> str:
        session.options = []
        session.step = BotStep.DATE
        return texts.prompt(session)

    async def _on_date(self, turn: _Turn) -> str:
        event_date = parse_date(turn.text)
        if event_date is None:
            raise _NotUnderstood("La fecha debe tener el formato DD/MM/AAAA.")
        if event_date <= texts.today_in_lima(self._clock.utcnow()):
            raise _NotUnderstood("La fecha debe ser posterior a hoy.")
        turn.session.event_date = event_date.isoformat()
        turn.session.step = BotStep.TIME
        return texts.prompt(turn.session)

    async def _on_time(self, turn: _Turn) -> str:
        event_time = parse_time(turn.text)
        if event_time is None:
            raise _NotUnderstood("La hora debe tener el formato HH:MM, por ejemplo 16:30.")
        session = turn.session
        session.event_time = event_time.strftime("%H:%M")
        if session.address and session.district and session.full_name:
            # Se cambió solo la fecha (alternativa o corrección): el resto ya está respondido.
            return await self._create_quote(turn)
        session.options = [MenuOption(district.lower(), district) for district in DISTRICTS]
        session.step = BotStep.DISTRICT
        return texts.prompt(session)

    async def _on_district(self, turn: _Turn) -> str:
        option = _require(pick_option(turn.normalized, turn.session.options))
        turn.session.district = option.title
        turn.session.options = []
        turn.session.step = BotStep.ADDRESS
        return texts.prompt(turn.session)

    async def _on_address(self, turn: _Turn) -> str:
        if len(turn.text) < _MIN_ADDRESS_LENGTH:
            raise _NotUnderstood("La dirección es muy corta.")
        turn.session.address = turn.text[:_MAX_ADDRESS_LENGTH]
        turn.session.step = BotStep.NAME
        return texts.prompt(turn.session)

    async def _on_name(self, turn: _Turn) -> str:
        name = " ".join(turn.text.split())
        if len(name) < _MIN_NAME_LENGTH or not any(char.isalpha() for char in name):
            raise _NotUnderstood("Necesito tu nombre completo.")
        session = turn.session
        session.full_name = name[:_MAX_NAME_LENGTH]
        session.options = [
            MenuOption("yes", "Yo proveo la movilidad"),
            MenuOption("no", "Necesito que cotice la movilidad"),
        ]
        session.step = BotStep.MOBILITY
        return texts.prompt(session)

    async def _on_mobility(self, turn: _Turn) -> str:
        option = pick_option(turn.normalized, turn.session.options)
        if option is not None:
            provides = option.key == "yes"
        elif turn.normalized in YES_WORDS:
            provides = True
        elif turn.normalized in NO_WORDS:
            provides = False
        else:
            raise _NotUnderstood
        turn.session.provides_mobility = provides
        turn.session.options = []
        turn.session.step = BotStep.OBSERVATIONS
        return texts.prompt(turn.session)

    async def _on_observations(self, turn: _Turn) -> str:
        if not turn.text:
            raise _NotUnderstood
        skipped = turn.normalized in SKIP_WORDS
        turn.session.observations = None if skipped else turn.text[:_MAX_OBSERVATIONS_LENGTH]
        return await self._create_quote(turn)

    async def _create_quote(self, turn: _Turn) -> str:
        """Crea la cotización y su link de pago; todo se encola en esta transacción (US-07).

        Con link: resumen y, en otro mensaje, el link. Sin credenciales: el resumen y la opción
        de pagar por Yape o transferencia, como siempre. Si el link falló o la vigencia es corta:
        resumen, datos de pago manual y aviso al encargado; el bot sigue esperando la captura
        (spec 10, 4.5 y 9.1).
        """

        session = turn.session
        quote = await turn.tx.create_quote.execute(
            CreateQuoteInput(
                package_id=UUID(_text(session.package_id)),
                event_date=date.fromisoformat(_text(session.event_date)),
                event_time=time.fromisoformat(_text(session.event_time)),
                location_address=_text(session.address),
                location_district=_text(session.district),
                client=ClientInput(
                    phone=turn.message.sender_phone.value, full_name=_text(session.full_name)
                ),
                theme_id=UUID(session.theme_id) if session.theme_id else None,
                extras=tuple(QuoteExtraInput(UUID(extra.key), 1) for extra in session.extras),
                client_provides_mobility=session.provides_mobility,
                observations=session.observations,
                source=QuoteSource.WHATSAPP,
            )
        )
        await link_created_quote(turn.tx, turn.message.conversation_id, quote, self._clock.utcnow())
        session.quote_id = str(quote.quote_id)
        session.quote_expires_at = quote.expires_at.isoformat()
        session.payment_link_url = session.payment_link_expires_at = None
        session.link_voided = False
        session.payment_checks = 0
        summary = texts.quote_summary(session, quote)
        result = await payments.create_link(turn.tx, quote.quote_id)
        if result.link is not None:
            await self._send(turn.tx, turn.message, summary)
            session.payment_link_url = result.link.checkout_url
            session.payment_link_expires_at = result.link.expires_at.isoformat()
            session.options = []
            session.step = BotStep.AWAITING_PAYMENT
            return texts.payment_link_message(
                advance=quote.advance_amount,
                checkout_url=result.link.checkout_url,
                expires_at=result.link.expires_at,
            )
        if not result.needs_manager:
            session.options = [MenuOption("pay", texts.PAY_ADVANCE)]
            session.step = BotStep.CONFIRM
            return f"{summary}\n\n{texts.prompt(session)}"
        await self._send(turn.tx, turn.message, summary)
        manual = await turn.tx.pay_advance.execute(quote.quote_id)
        session.options = []
        session.step = BotStep.PAID
        attention = payments.link_attention(result.reason)
        turn.notify_manager(attention, quote.quote_id)
        if self._payment_handoff:
            turn.handoff = _PendingHandoff(
                texts.PAYMENT_ATTENTION_HANDOFF,
                payments.PAYMENT_HANDOFF_REASON,
                payments.attention_note(attention),
            )
        return f"{texts.PAYMENT_LINK_UNAVAILABLE}\n\n{texts.payment_instructions(manual)}"

    async def _on_confirm(self, turn: _Turn) -> str:
        session = turn.session
        option = pick_option(turn.normalized, session.options)
        if option is None and turn.normalized not in _PAY_WORDS:
            raise _NotUnderstood
        result = await turn.tx.pay_advance.execute(UUID(_text(session.quote_id)))
        if result.status is not QuoteStatus.PAYMENT_STARTED:
            raise InvalidQuoteStateError("El pago no quedó iniciado.")
        session.options = []
        session.step = BotStep.PAID
        return texts.payment_instructions(result)

    async def _on_alternatives(self, turn: _Turn) -> str:
        session = turn.session
        if session.link_voided and session.quote_id and says_already_paid(turn.normalized):
            # 4.4: Mercado Pago pudo cobrar el link antes de que se aplicara su anulación.
            return await self._check_payment(turn, renew=False)
        option = _require(pick_option(turn.normalized, session.options))
        if option.key == "handoff":
            raise _HandoffChosen
        if option.key == "other":
            return self._ask_date(session)
        moment = option.key.removeprefix("alt:")
        session.event_date, session.event_time = moment.split("T")
        return await self._create_quote(turn)

    async def _on_paid(self, turn: _Turn) -> str:
        # Los comprobantes (adjuntos) los atiende ``_on_receipt`` antes de llegar aquí.
        if says_already_paid(turn.normalized):
            # 4.3.4: primero se busca en Mercado Pago; si no está, se pide la captura.
            return await self._check_payment(turn, renew=False)
        return texts.ALREADY_PAID

    async def _on_awaiting_payment(self, turn: _Turn) -> str:
        """Link enviado: "ya pagué", Yape o transferencia, o un recordatorio del link."""

        session = turn.session
        if says_already_paid(turn.normalized):
            return await self._check_payment(turn, renew=True)
        if self._quote_expired(session):
            return await self._renew_quote(turn)
        if asks_for_manual_payment(turn.normalized):
            try:
                manual = await turn.tx.pay_advance.execute(UUID(_text(session.quote_id)))
            except QuoteExpiredError:
                return await self._renew_quote(turn)
            # Sigue esperando el pago: el link vale igual y "ya pagué" lo sigue buscando.
            return texts.payment_instructions(manual)
        url, expires_at = session.payment_link_url, session.payment_link_expires_at
        if url and expires_at and self._clock.utcnow() < datetime.fromisoformat(expires_at):
            return texts.payment_link_reminder(
                checkout_url=url, expires_at=datetime.fromisoformat(expires_at)
            )
        return texts.PAYMENT_LINK_EXPIRED

    async def _on_payment_approved(self, turn: _Turn) -> str:
        return texts.PAYMENT_APPROVED_FOLLOW_UP

    async def _on_payment_in_review(self, turn: _Turn) -> str:
        # Un encargado valida el pago; si lo aprueba, la sesión avanza al siguiente mensaje.
        return texts.PAYMENT_IN_REVIEW_FOLLOW_UP

    async def _check_payment(self, turn: _Turn, *, renew: bool) -> str:
        """4.2: busca el pago en Mercado Pago y responde según lo encontrado.

        Un pago registrado en esta comprobación ya dejó su aviso en el outbox (misma transacción
        que el pago): el bot no lo repite y solo mueve la sesión.
        """

        session = turn.session
        result = await payments.check(turn.tx, UUID(_text(session.quote_id)))
        if result.status is PaymentCheckStatus.GATEWAY_DISABLED:
            # Sin Mercado Pago no hay dónde buscar el pago: la respuesta de develop.
            return texts.ALREADY_PAID
        state = payments.state_for(result.status)
        if state is not None:
            session.payment_checks = 0
            session.options = []
            session.step = (
                BotStep.PAYMENT_APPROVED
                if state is payments.PaymentState.APPROVED
                else BotStep.PAYMENT_IN_REVIEW
            )
            note = payments.check_handoff_note(result) if self._payment_handoff else None
            if note is not None:
                turn.handoff = _PendingHandoff(
                    texts.PAYMENT_ATTENTION_HANDOFF, payments.PAYMENT_HANDOFF_REASON, note
                )
            return payments.check_reply(result) or ""
        if renew and result.quote_expired:
            return await self._renew_quote(turn)
        session.payment_checks += 1
        turn.notify_manager(PaymentAttentionReason.PAYMENT_NOT_FOUND, session.quote_id)
        if session.payment_checks >= payments.MAX_PAYMENT_CHECKS:
            # El cliente insiste (US-27): ahora sí se deriva a un encargado.
            turn.handoff = _PendingHandoff(
                texts.PAYMENT_NOT_FOUND_HANDOFF,
                "payment_not_found",
                payments.PAYMENT_NOT_FOUND_NOTE,
            )
            return ""
        if session.step is BotStep.ALTERNATIVES:
            # Tras un link anulado el cliente sigue eligiendo otra fecha o un encargado.
            return f"{texts.PAYMENT_NOT_REFLECTED}\n\n{texts.menu(session.options)}"
        return texts.PAYMENT_NOT_REFLECTED

    async def _renew_quote(self, turn: _Turn) -> str:
        """4.7: la cotización venció; se crea una nueva con los mismos datos y su propio link."""

        await self._send(turn.tx, turn.message, texts.QUOTE_RENEWED)
        return await self._create_quote(turn)

    def _quote_expired(self, session: BotSession) -> bool:
        if not session.quote_expires_at:
            return False
        return self._clock.utcnow() >= datetime.fromisoformat(session.quote_expires_at)

    def _offer_alternatives(self, session: BotSession, error: AvailabilityRejectedError) -> str:
        options = [
            MenuOption(
                f"alt:{alternative.event_date.isoformat()}T{alternative.event_time:%H:%M}",
                f"{texts.format_date(alternative.event_date)} a las {alternative.event_time:%H:%M}",
            )
            for alternative in error.alternatives
        ]
        options.append(MenuOption("other", texts.OTHER_DATE))
        if error.handoff_available:
            options.append(MenuOption("handoff", texts.TALK_TO_A_PERSON))
        session.options = options
        session.step = BotStep.ALTERNATIVES
        return texts.prompt(session)


# Pasos en que una captura es un comprobante de pago (C3); tras la aprobación, la captura
# avisa al encargado de un posible duplicado (C7).
_PAYMENT_STEPS = frozenset(
    {
        BotStep.PAID,
        BotStep.AWAITING_PAYMENT,
        BotStep.PAYMENT_APPROVED,
        BotStep.PAYMENT_IN_REVIEW,
    }
)


@dataclass(frozen=True)
class _AwaitingReceipt:
    """Sesión de un cliente que ya inició el pago y debe enviar su comprobante."""

    session: BotSession | AgentSession
    quote_id: UUID
    summary: str | None


def _awaiting_receipt(stored: dict[str, Any] | None) -> _AwaitingReceipt | None:
    if stored is None:
        return None
    menu = BotSession.from_dict(dict(stored))
    if menu is not None:
        if menu.step in _PAYMENT_STEPS and menu.quote_id:
            return _AwaitingReceipt(menu, UUID(menu.quote_id), menu_summary(menu))
        return None
    agent = AgentSession.from_dict(stored)
    if agent is not None and agent.payment_started and agent.quote_id:
        return _AwaitingReceipt(agent, UUID(agent.quote_id), agent_summary(agent))
    return None


def _after_receipt(awaiting: _AwaitingReceipt, result: ReceiptResult) -> dict[str, Any]:
    """Sesión tras el comprobante: en revisión (o aprobada, si ya estaba pagado)."""

    session = awaiting.session
    if isinstance(session, BotSession):
        current = session.to_dict()
        if result.state is None:
            return current
        moved = payments.apply_payment_state(current, awaiting.quote_id, result.state)
        return moved if moved is not None else current
    if result.state is not None:
        if session.payment_state != payments.PaymentState.APPROVED.value:
            session.payment_state = result.state.value
        session.payment_checks = 0
    # El agente no vio este turno: queda en su historial para el siguiente.
    session.history = trim_history(
        [
            *session.history,
            LlmMessage(LlmRole.USER, ATTACHMENT_PLACEHOLDER),
            LlmMessage(LlmRole.ASSISTANT, result.reply),
        ]
    )
    return session.to_dict()


def _restore(snapshot: dict[str, Any]) -> BotSession:
    """Sesión tal como estaba antes del turno que falló."""

    session = BotSession.from_dict(dict(snapshot))
    if session is None:
        raise ValueError("La instantánea de la sesión no es válida")
    return session


def _require[T](value: T | None) -> T:
    """La respuesta del cliente o, si no corresponde a ninguna opción, ``_NotUnderstood``."""

    if value is None:
        raise _NotUnderstood
    return value


def _text(value: str | None) -> str:
    if value is None:
        raise ValueError("Falta un dato de la sesión")
    return value
