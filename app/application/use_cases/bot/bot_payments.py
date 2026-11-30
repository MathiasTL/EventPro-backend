"""Link de pago y "ya pagué" para los dos motores del bot (spec 10, 4.1 a 4.3 y 4.7).

El agente y el motor de menús comparten estas piezas: crear el link en la transacción del turno,
comprobar el pago, la respuesta que corresponde y el estado del pago en la sesión.

Los avisos de pago no sacan al bot de la conversación (4.5): el encargado recibe el aviso
``payment.attention_required`` y el bot sigue respondiendo. Solo se deriva cuando el cliente
insiste ("ya pagué" por segunda vez sin pago, US-27) o pide hablar con un encargado; esa
derivación usa el motivo ``PAYMENT_RECEIPT`` con el detalle en la nota del resumen.
"""

from enum import StrEnum
from typing import Any
from uuid import UUID

from app.application.dtos.language_model_dto import LlmMessage, LlmRole
from app.application.dtos.payment_attention_dto import PaymentAttentionReason
from app.application.dtos.payment_link_dto import (
    NoLinkReason,
    PaymentCheckResult,
    PaymentCheckStatus,
    PaymentLinkResult,
)
from app.application.ports.output.bot_unit_of_work_port import BotTransaction
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.agent_session import AgentSession, trim_history
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.domain.entities.payment import PaymentValidationStatus

# "Ya pagué" sin pago encontrado: a la segunda vez seguida se deriva a un encargado (US-27).
MAX_PAYMENT_CHECKS = 2

PAYMENT_NOT_FOUND_NOTE = "El cliente dice que pagó y no hay pago en Mercado Pago"


class PaymentState(StrEnum):
    """Lo que la sesión sabe del pago del adelanto."""

    # El adelanto está pagado (también si llegó un segundo pago, que se devuelve).
    APPROVED = "APPROVED"
    # Un encargado revisa el pago o el comprobante.
    IN_REVIEW = "IN_REVIEW"


async def create_link(tx: BotTransaction, quote_id: UUID) -> PaymentLinkResult:
    """Link de la cotización recién creada; sin el puerto, se comporta como sin credenciales."""

    if tx.create_payment_link is None:
        return PaymentLinkResult(None, NoLinkReason.GATEWAY_DISABLED)
    return await tx.create_payment_link.execute(quote_id)


async def check(tx: BotTransaction, quote_id: UUID) -> PaymentCheckResult:
    if tx.check_payment is None:
        return PaymentCheckResult(PaymentCheckStatus.NOT_FOUND)
    return await tx.check_payment.execute(quote_id)


def link_attention(reason: NoLinkReason | None) -> PaymentAttentionReason:
    if reason is NoLinkReason.VALIDITY_TOO_SHORT:
        return PaymentAttentionReason.LINK_TOO_SHORT
    return PaymentAttentionReason.LINK_FAILED


def check_reply(result: PaymentCheckResult) -> str | None:
    """Respuesta del bot a un "ya pagué" con pago encontrado; ``None`` si no debe decir nada.

    Si el procesamiento ya encoló el aviso en la transacción del pago, el bot no lo repite; si
    el pago ya estaba registrado, el cliente recibe un recordatorio en lugar del mismo aviso.
    """

    if result.status is PaymentCheckStatus.ALREADY_APPROVED:
        return texts.PAYMENT_APPROVED_FOLLOW_UP
    first = {
        PaymentCheckStatus.APPROVED: texts.PAYMENT_APPROVED,
        PaymentCheckStatus.CONFIRMING: texts.PAYMENT_CONFIRMING,
        PaymentCheckStatus.DUPLICATE: texts.PAYMENT_DUPLICATE,
    }
    again = {
        PaymentCheckStatus.APPROVED: texts.PAYMENT_APPROVED_FOLLOW_UP,
        PaymentCheckStatus.CONFIRMING: texts.PAYMENT_IN_REVIEW_FOLLOW_UP,
        PaymentCheckStatus.DUPLICATE: texts.PAYMENT_DUPLICATE_FOLLOW_UP,
    }
    if result.repeated:
        return again.get(result.status)
    if result.client_notified:
        return None
    return first.get(result.status)


def state_for(status: PaymentCheckStatus) -> PaymentState | None:
    if status is PaymentCheckStatus.CONFIRMING:
        return PaymentState.IN_REVIEW
    if status in (
        PaymentCheckStatus.APPROVED,
        PaymentCheckStatus.ALREADY_APPROVED,
        PaymentCheckStatus.DUPLICATE,
    ):
        return PaymentState.APPROVED
    return None


async def stored_payment_state(tx: BotTransaction, quote_id: UUID) -> PaymentState | None:
    """Estado del adelanto en la base, para corregir una sesión que no se llegó a actualizar."""

    if tx.payments is None:
        return None
    if await tx.payments.find_verified_advance(quote_id) is not None:
        return PaymentState.APPROVED
    active = await tx.payments.find_active_advance(quote_id)
    if active is not None and active.validation_status in (
        PaymentValidationStatus.PENDING_VERIFICATION,
        PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL,
    ):
        return PaymentState.IN_REVIEW
    return None


# Pasos del motor de menús que esperan un pago y pueden avanzar según el estado guardado.
_MENU_ADVANCES = {
    PaymentState.APPROVED: frozenset(
        {BotStep.PAID, BotStep.AWAITING_PAYMENT, BotStep.PAYMENT_IN_REVIEW}
    ),
    PaymentState.IN_REVIEW: frozenset({BotStep.PAID, BotStep.AWAITING_PAYMENT}),
}
_STATE_NOTES = {
    PaymentState.APPROVED: texts.PAYMENT_APPROVED,
    PaymentState.IN_REVIEW: texts.PAYMENT_CONFIRMING,
}


def waiting_quote(stored: dict[str, Any] | None) -> UUID | None:
    """Cotización cuyo pago espera la sesión guardada, o ``None``."""

    if stored is None:
        return None
    menu = BotSession.from_dict(dict(stored))
    if menu is not None:
        waiting = _MENU_ADVANCES[PaymentState.APPROVED]
        return UUID(menu.quote_id) if menu.quote_id and menu.step in waiting else None
    agent = AgentSession.from_dict(stored)
    if agent is None or not agent.quote_id or not agent.payment_started:
        return None
    return None if agent.payment_state == PaymentState.APPROVED.value else UUID(agent.quote_id)


def apply_payment_state(
    stored: dict[str, Any] | None,
    quote_id: UUID,
    state: PaymentState,
    *,
    note: str | None = None,
) -> dict[str, Any] | None:
    """Sesión con el pago en ``state``, o ``None`` si no hay nada que cambiar.

    El motor de menús pasa al paso que corresponde (nunca retrocede de aprobado a revisión);
    el agente anota el aviso en su historial una sola vez por estado.
    """

    if stored is None:
        return None
    menu = BotSession.from_dict(dict(stored))
    if menu is not None:
        if menu.quote_id != str(quote_id) or menu.step not in _MENU_ADVANCES[state]:
            return None
        menu.step = (
            BotStep.PAYMENT_APPROVED
            if state is PaymentState.APPROVED
            else BotStep.PAYMENT_IN_REVIEW
        )
        menu.options, menu.payment_checks = [], 0
        return menu.to_dict()
    agent = AgentSession.from_dict(stored)
    if agent is None or agent.quote_id != str(quote_id) or agent.payment_state == state.value:
        return None
    if agent.payment_state == PaymentState.APPROVED.value:
        return None
    agent.payment_state = state.value
    agent.payment_started = True
    agent.payment_checks = 0
    agent.history = trim_history(
        [*agent.history, LlmMessage(LlmRole.ASSISTANT, note or _STATE_NOTES[state])]
    )
    return agent.to_dict()
