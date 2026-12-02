"""El link de pago de Mercado Pago en el bot (spec 10, fases 5 y 7): motor de menús y agente.

Desde la fase 7 los avisos de pago no derivan: el encargado recibe ``payment.attention_required``
y el bot sigue. Solo la insistencia ("ya pagué" dos veces sin pago) o pedir un encargado derivan.
Aquí PAYMENT_ATTENTION_HANDOFF es false (con true: ``test_payment_attention_handoff``).
"""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from app.application.dtos.language_model_dto import LlmRole
from app.application.dtos.messaging_dto import ConversationStatus
from app.application.dtos.payment_attention_dto import PaymentAttentionReason
from app.application.dtos.payment_link_dto import (
    NoLinkReason,
    PaymentCheckResult,
    PaymentCheckStatus,
)
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot import bot_payments as payments
from app.application.use_cases.bot.agent_session import AgentSession
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.domain.entities.conversation_link import HandoffReason
from app.domain.entities.payment import PaymentValidationStatus
from app.domain.entities.quote import QuoteStatus
from app.domain.exceptions.quote_exceptions import QuoteAlreadyConvertedError
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    BotHarness,
    add_receipt_file,
    receipt_attachment,
)
from tests.application.test_conversation_agent import QUOTE_ARGS

# La cotización falsa vence 24 horas después del reloj del arnés (09/10/2026 15:00 UTC).
LINK_EXPIRY_TEXT = "10/10/2026 10:00 (hora de Lima)"
YAPE_LINE = "Yape: +51900111222"


def _menu_bot() -> BotHarness:
    return BotHarness(payments=True)


async def _quoted(bot: BotHarness) -> str:
    """Recorre el menú hasta crear la cotización y devuelve lo enviado en ese turno."""

    await bot.run(*HAPPY_PATH[:-1])
    return await bot.say(HAPPY_PATH[-1])


async def _menu_session(bot: BotHarness) -> BotSession:
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    session = BotSession.from_dict(stored)
    assert session is not None
    return session


def _quote_status(bot: BotHarness, quote_id: str | UUID) -> QuoteStatus:
    return bot.quotes.get_quote(UUID(str(quote_id))).status


def _handed_off(bot: BotHarness) -> bool:
    return bot.messaging.statuses == [(CONVERSATION_ID, ConversationStatus.HUMAN)]


def _not_handed_off(bot: BotHarness) -> bool:
    link = bot.links.links.get(CONVERSATION_ID)
    return bot.messaging.statuses == [] and (link is None or link.handoff_reason is None)


def _handoff_summary(bot: BotHarness) -> str:
    link = bot.links.links[CONVERSATION_ID]
    assert link.handoff_reason is HandoffReason.PAYMENT_RECEIPT
    return link.handoff_summary or ""


# --- Texto del link ----------------------------------------------------------------------------


def test_the_link_message_shows_amount_link_lima_time_and_the_manual_alternative() -> None:
    text = texts.payment_link_message(
        advance=Decimal("120.50"),
        checkout_url="https://mp.test/checkout?pref_id=x",
        expires_at=datetime(2026, 12, 2, 14, 0, tzinfo=UTC),
    )
    assert "S/ 120.50" in text
    assert "agendamos tu evento" in text
    assert "https://mp.test/checkout?pref_id=x" in text
    assert "02/12/2026 09:00 (hora de Lima)" in text
    assert "Yape o transferencia" in text


# --- Motor de menús: creación -------------------------------------------------------------------


async def test_menu_sends_the_summary_and_then_the_link_in_the_same_turn() -> None:
    bot = _menu_bot()

    sent = await _quoted(bot)

    summary, link_message = bot.sent[-2], bot.sent[-1]
    assert sent == f"{summary}\n{link_message}"
    assert summary.startswith("Este es el resumen de tu cotización")
    assert "https://mp.test/checkout?pref_id=pref-1" in link_message
    assert LINK_EXPIRY_TEXT in link_message
    assert "S/ 100.00" in link_message
    session = await _menu_session(bot)
    assert session.step is BotStep.AWAITING_PAYMENT
    assert session.payment_link_url == "https://mp.test/checkout?pref_id=pref-1"
    assert _quote_status(bot, session.quote_id or "") is QuoteStatus.PAYMENT_STARTED
    assert bot.messaging.statuses == []


@pytest.mark.parametrize(
    ("reason", "attention"),
    [
        (NoLinkReason.GATEWAY_UNAVAILABLE, PaymentAttentionReason.LINK_FAILED),
        (NoLinkReason.GATEWAY_REJECTED, PaymentAttentionReason.LINK_FAILED),
        (NoLinkReason.UNEXPECTED_ERROR, PaymentAttentionReason.LINK_FAILED),
        (NoLinkReason.VALIDITY_TOO_SHORT, PaymentAttentionReason.LINK_TOO_SHORT),
    ],
)
async def test_menu_without_link_sends_the_manual_path_and_tells_the_manager(
    reason: NoLinkReason, attention: PaymentAttentionReason
) -> None:
    bot = _menu_bot()
    assert bot.payment_link is not None
    bot.payment_link.reason = reason

    await _quoted(bot)

    summary, manual = bot.sent[-2:]
    assert summary.startswith("Este es el resumen de tu cotización")
    assert manual.startswith(texts.PAYMENT_LINK_UNAVAILABLE)
    assert YAPE_LINE in manual and "mp.test" not in manual
    (quote,) = bot.quotes.quotes()
    assert quote.status is QuoteStatus.PAYMENT_STARTED
    (notice,) = bot.attention.notices
    assert notice.reason is attention
    assert notice.quote_id == quote.id and notice.conversation_id == CONVERSATION_ID
    # El bot sigue: espera la captura del camino manual.
    assert _not_handed_off(bot)
    assert (await _menu_session(bot)).step is BotStep.PAID
    assert await bot.say("hola") == texts.ALREADY_PAID


async def test_menu_without_credentials_keeps_the_manual_option_and_no_handoff() -> None:
    bot = _menu_bot()
    assert bot.payment_link is not None
    bot.payment_link.reason = NoLinkReason.GATEWAY_DISABLED

    sent = await _quoted(bot)

    assert sent.endswith(texts.prompt(await _menu_session(bot)))
    assert texts.PAY_ADVANCE in sent and "mp.test" not in sent
    assert (await _menu_session(bot)).step is BotStep.CONFIRM
    assert bot.messaging.statuses == []
    # Sin credenciales es la configuración (sección 8), no un aviso.
    assert bot.attention.notices == []


async def test_menu_without_the_port_behaves_as_before() -> None:
    bot = BotHarness()
    sent = await _quoted(bot)
    assert texts.PAY_ADVANCE in sent
    assert (await _menu_session(bot)).step is BotStep.CONFIRM


# --- Motor de menús: esperando el pago -----------------------------------------------------------


async def test_menu_already_paid_with_an_approved_payment() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.APPROVED)]

    assert await bot.say("Ya pagué!") == texts.PAYMENT_APPROVED
    session = await _menu_session(bot)
    assert session.step is BotStep.PAYMENT_APPROVED
    assert bot.payment_check.calls == [UUID(session.quote_id or "")]
    assert await bot.say("gracias") == texts.PAYMENT_APPROVED_FOLLOW_UP


async def test_menu_already_paid_does_not_repeat_what_the_payment_already_queued() -> None:
    """El procesamiento encoló "Pago aprobado" con el pago: el turno no lo repite."""

    bot = _menu_bot()
    await _quoted(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [
        PaymentCheckResult(PaymentCheckStatus.APPROVED, client_notified=True)
    ]

    assert await bot.say("ya pagué") == ""
    assert (await _menu_session(bot)).step is BotStep.PAYMENT_APPROVED


async def test_menu_already_paid_without_payment_and_then_insisting() -> None:
    bot = _menu_bot()
    await _quoted(bot)

    assert await bot.say("ya pagué") == texts.PAYMENT_NOT_REFLECTED
    assert (await _menu_session(bot)).payment_checks == 1
    assert bot.attention.reasons == ["PAYMENT_NOT_FOUND"]
    assert _not_handed_off(bot)
    # La insistencia sí deriva (US-27), con el motivo PAYMENT_RECEIPT.
    assert await bot.say("ya hice el pago") == texts.PAYMENT_NOT_FOUND_HANDOFF
    assert _handed_off(bot)
    assert payments.PAYMENT_NOT_FOUND_NOTE in _handoff_summary(bot)
    assert await bot.sessions.get(CONVERSATION_ID) is None
    assert bot.attention.reasons == ["PAYMENT_NOT_FOUND", "PAYMENT_NOT_FOUND"]


async def test_menu_asking_for_a_person_still_hands_off() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    assert await bot.say("quiero hablar con un asesor") == texts.HANDOFF_REQUESTED
    assert _handed_off(bot)


@pytest.mark.parametrize(
    ("status", "reply", "step", "follow_up"),
    [
        (
            PaymentCheckStatus.CONFIRMING,
            texts.PAYMENT_CONFIRMING,
            BotStep.PAYMENT_IN_REVIEW,
            texts.PAYMENT_IN_REVIEW_FOLLOW_UP,
        ),
        (
            PaymentCheckStatus.DUPLICATE,
            texts.PAYMENT_DUPLICATE,
            BotStep.PAYMENT_APPROVED,
            texts.PAYMENT_APPROVED_FOLLOW_UP,
        ),
    ],
)
async def test_menu_payment_found_for_review_keeps_the_bot(
    status: PaymentCheckStatus, reply: str, step: BotStep, follow_up: str
) -> None:
    bot = _menu_bot()
    await _quoted(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(status)]

    assert await bot.say("ya pagué") == reply
    assert _not_handed_off(bot)
    assert (await _menu_session(bot)).step is step
    assert await bot.say("¿y entonces?") == follow_up


@pytest.mark.parametrize(
    ("status", "follow_up"),
    [
        (PaymentCheckStatus.CONFIRMING, texts.PAYMENT_IN_REVIEW_FOLLOW_UP),
        (PaymentCheckStatus.DUPLICATE, texts.PAYMENT_DUPLICATE_FOLLOW_UP),
    ],
)
async def test_menu_a_payment_already_registered_gets_a_reminder_not_the_same_notice(
    status: PaymentCheckStatus, follow_up: str
) -> None:
    bot = _menu_bot()
    await _quoted(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(status, repeated=True)]
    assert await bot.say("ya pagué") == follow_up


async def test_menu_asking_for_yape_sends_the_manual_details_and_keeps_waiting() -> None:
    bot = _menu_bot()
    await _quoted(bot)

    reply = await bot.say("prefiero pagar por Yape")

    assert YAPE_LINE in reply
    assert (await _menu_session(bot)).step is BotStep.AWAITING_PAYMENT
    assert bot.messaging.statuses == []


async def test_menu_any_other_message_reminds_the_link() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    reply = await bot.say("ok, gracias")
    assert "https://mp.test/checkout?pref_id=pref-1" in reply
    assert LINK_EXPIRY_TEXT in reply


async def test_menu_after_the_link_expired_does_not_offer_it() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    session = await _menu_session(bot)
    session.payment_link_expires_at = (bot.clock.now - timedelta(minutes=1)).isoformat()
    await bot.sessions.save(CONVERSATION_ID, session.to_dict())
    assert await bot.say("hola") == texts.PAYMENT_LINK_EXPIRED


async def test_menu_receipt_after_the_link_is_registered_and_the_manager_told() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    add_receipt_file(bot)

    reply = await bot.say("", attachments=[receipt_attachment()])

    assert reply == texts.RECEIPT_REGISTERED
    session_quote = bot.quotes.quotes()[0].id
    assert bot.register_receipt.registered == [(session_quote, "evidence/receipt-1.png")]
    assert _not_handed_off(bot)
    (notice,) = bot.attention.notices
    assert notice.reason is PaymentAttentionReason.RECEIPT_RECEIVED
    assert notice.payment_id == bot.register_receipt.payment_ids[0]
    assert notice.quote_id == session_quote and notice.conversation_id == CONVERSATION_ID
    assert (await _menu_session(bot)).step is BotStep.PAYMENT_IN_REVIEW
    assert await bot.say("¿ya está?") == texts.PAYMENT_IN_REVIEW_FOLLOW_UP


async def test_menu_receipt_for_a_converted_quote_is_a_possible_duplicate() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    add_receipt_file(bot)
    bot.register_receipt.error = QuoteAlreadyConvertedError("ya pagada")

    reply = await bot.say("", attachments=[receipt_attachment()])

    assert reply.startswith(texts.RECEIPT_POSSIBLE_DUPLICATE)
    assert bot.register_receipt.registered == []
    assert bot.storage.deleted == ["evidence/receipt-1.png"]
    assert _not_handed_off(bot)
    assert bot.attention.reasons == ["DUPLICATE"]
    assert (await _menu_session(bot)).step is BotStep.PAYMENT_APPROVED


async def test_menu_receipt_after_approval_is_also_checked_as_duplicate() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.APPROVED)]
    await bot.say("ya pagué")
    add_receipt_file(bot)
    bot.register_receipt.error = QuoteAlreadyConvertedError("ya pagada")

    reply = await bot.say("", attachments=[receipt_attachment()])

    assert reply.startswith(texts.RECEIPT_POSSIBLE_DUPLICATE)


async def test_menu_client_returning_after_expiry_gets_a_new_quote_with_its_own_link() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    old_quote = (await _menu_session(bot)).quote_id
    bot.clock.advance(timedelta(hours=25))

    await bot.say("quiero pagar")

    renewed, summary, link_message = bot.sent[-3:]
    assert renewed == texts.QUOTE_RENEWED
    assert summary.startswith("Este es el resumen de tu cotización")
    assert "pref_id=pref-2" in link_message
    assert "11/10/2026 11:00 (hora de Lima)" in link_message
    session = await _menu_session(bot)
    assert session.quote_id != old_quote
    assert session.step is BotStep.AWAITING_PAYMENT
    # La vencida no se toca: no se reabre ni se cobra.
    assert _quote_status(bot, old_quote or "") is QuoteStatus.PAYMENT_STARTED
    assert bot.payment_link is not None and len(bot.payment_link.calls) == 2


async def test_menu_already_paid_after_expiry_without_payment_renews_the_quote() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [
        PaymentCheckResult(PaymentCheckStatus.NOT_FOUND, quote_expired=True)
    ]

    await bot.say("ya pagué")

    assert texts.QUOTE_RENEWED in bot.sent
    assert "pref_id=pref-2" in bot.sent[-1]


async def test_menu_manual_path_already_paid_asks_for_the_receipt() -> None:
    """4.3.4: con los datos de Yape enviados, "ya pagué" busca primero en Mercado Pago."""

    bot = _menu_bot()
    assert bot.payment_link is not None
    bot.payment_link.reason = NoLinkReason.GATEWAY_DISABLED
    await _quoted(bot)
    await bot.say("1")  # Pagar adelanto
    assert (await _menu_session(bot)).step is BotStep.PAID

    assert await bot.say("ya pagué") == texts.PAYMENT_NOT_REFLECTED
    assert await bot.say("hola") == texts.ALREADY_PAID


# --- Agente --------------------------------------------------------------------------------------


def _agent_bot(*steps: Any) -> tuple[BotHarness, ScriptedLanguageModel]:
    model = ScriptedLanguageModel(list(steps))
    return BotHarness(model=model, payments=True), model


async def _agent_session(bot: BotHarness) -> AgentSession:
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    session = AgentSession.from_dict(stored)
    assert session is not None
    return session


def _tool_results(model: ScriptedLanguageModel) -> list[dict[str, Any]]:
    return [json.loads(m.content) for m in model.calls[-1].messages if m.role is LlmRole.TOOL]


def _last_tool_result(model: ScriptedLanguageModel) -> dict[str, Any]:
    return _tool_results(model)[-1]


async def test_agent_create_quote_sends_summary_and_link_and_starts_the_payment() -> None:
    bot, model = _agent_bot(call("create_quote", **QUOTE_ARGS), say("Paga con el link 😊"))

    await bot.say("sí, confirmo")

    summary, link_message, follow_up = bot.sent
    assert summary.startswith("Este es el resumen de tu cotización")
    assert "pref_id=pref-1" in link_message and LINK_EXPIRY_TEXT in link_message
    assert follow_up == "Paga con el link 😊"
    result = _last_tool_result(model)
    assert result["payment_link_sent"] is True
    assert result["payment_link_expires_at"] == "10/10/2026 10:00"
    session = await _agent_session(bot)
    assert session.payment_started is True and session.manual_instructions_sent is False
    (quote,) = bot.quotes.quotes()
    assert quote.status is QuoteStatus.PAYMENT_STARTED


@pytest.mark.parametrize(
    ("reason", "attention"),
    [
        (NoLinkReason.GATEWAY_UNAVAILABLE, PaymentAttentionReason.LINK_FAILED),
        (NoLinkReason.VALIDITY_TOO_SHORT, PaymentAttentionReason.LINK_TOO_SHORT),
    ],
)
async def test_agent_without_link_sends_the_manual_path_and_tells_the_manager(
    reason: NoLinkReason, attention: PaymentAttentionReason
) -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS), say("Envía la captura cuando pagues.")
    )
    assert bot.payment_link is not None
    bot.payment_link.reason = reason

    await bot.say("sí, confirmo")

    summary, manual, follow_up = bot.sent
    assert summary.startswith("Este es el resumen")
    assert manual.startswith(texts.PAYMENT_LINK_UNAVAILABLE) and YAPE_LINE in manual
    assert follow_up == "Envía la captura cuando pagues."
    assert _last_tool_result(model)["manual_instructions_sent_to_client"] is True
    assert _not_handed_off(bot)
    (notice,) = bot.attention.notices
    assert notice.reason is attention and notice.conversation_id == CONVERSATION_ID
    session = await _agent_session(bot)
    assert session.payment_started and session.manual_instructions_sent


async def test_agent_without_credentials_keeps_the_previous_flow() -> None:
    bot, model = _agent_bot(call("create_quote", **QUOTE_ARGS), say("¿Pagamos el adelanto?"))
    assert bot.payment_link is not None
    bot.payment_link.reason = NoLinkReason.GATEWAY_DISABLED

    await bot.say("sí, confirmo")

    assert len(bot.sent) == 2
    assert _last_tool_result(model)["payment_link_sent"] is False
    assert (await _agent_session(bot)).payment_started is False


async def test_agent_check_payment_approved() -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        call("check_payment"),
        say("¡Gracias!"),
    )
    await bot.say("sí, confirmo")
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.APPROVED)]

    reply = await bot.say("ya pagué")

    assert reply == f"{texts.PAYMENT_APPROVED}\n¡Gracias!"
    assert _last_tool_result(model)["status"] == "APPROVED"


async def test_agent_check_payment_not_found_and_then_insisting() -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        call("check_payment"),
        say("Revisa en unos minutos."),
        call("check_payment", call_id="call_2"),
    )
    await bot.say("sí, confirmo")

    first = await bot.say("ya pagué")
    assert first == f"{texts.PAYMENT_NOT_REFLECTED}\nRevisa en unos minutos."
    assert (await _agent_session(bot)).payment_checks == 1

    assert bot.attention.reasons == ["PAYMENT_NOT_FOUND"] and _not_handed_off(bot)

    second = await bot.say("ya pagué, de verdad")
    assert second == texts.PAYMENT_NOT_FOUND_HANDOFF
    assert _handed_off(bot)
    assert payments.PAYMENT_NOT_FOUND_NOTE in _handoff_summary(bot)


@pytest.mark.parametrize(
    ("status", "reply", "state"),
    [
        (PaymentCheckStatus.CONFIRMING, texts.PAYMENT_CONFIRMING, "IN_REVIEW"),
        (PaymentCheckStatus.DUPLICATE, texts.PAYMENT_DUPLICATE, "APPROVED"),
    ],
)
async def test_agent_check_payment_in_review_keeps_the_bot(
    status: PaymentCheckStatus, reply: str, state: str
) -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        call("check_payment"),
        say("Un encargado lo revisa."),
    )
    await bot.say("sí, confirmo")
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(status)]

    assert await bot.say("ya pagué") == f"{reply}\nUn encargado lo revisa."
    assert _last_tool_result(model)["status"] == status.value
    assert _not_handed_off(bot)
    assert (await _agent_session(bot)).payment_state == state


async def test_agent_check_payment_already_queued_sends_nothing_more() -> None:
    bot, _ = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        call("check_payment"),
        say("¡Listo!"),
    )
    await bot.say("sí, confirmo")
    assert bot.payment_check is not None
    bot.payment_check.results = [
        PaymentCheckResult(PaymentCheckStatus.APPROVED, client_notified=True)
    ]
    assert await bot.say("ya pagué") == "¡Listo!"


async def test_agent_pay_advance_after_the_link_sends_yape_details_once() -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        call("pay_advance"),
        say("Envía la captura cuando pagues."),
        call("pay_advance", call_id="call_2"),
        say("Ya tienes los datos."),
    )
    await bot.say("sí, confirmo")

    reply = await bot.say("mejor por Yape")
    assert YAPE_LINE in reply
    session = await _agent_session(bot)
    assert session.payment_started and session.manual_instructions_sent

    await bot.say("otra vez los datos")
    assert _last_tool_result(model)["already_started"] is True


async def test_agent_receipt_after_the_link_is_registered() -> None:
    bot, _ = _agent_bot(call("create_quote", **QUOTE_ARGS), say("Paga con el link."))
    await bot.say("sí, confirmo")
    add_receipt_file(bot)

    reply = await bot.say("", attachments=[receipt_attachment()])

    assert reply == texts.RECEIPT_REGISTERED
    assert len(bot.register_receipt.registered) == 1
    assert _not_handed_off(bot)
    assert bot.attention.reasons == ["RECEIPT_RECEIVED"]
    session = await _agent_session(bot)
    assert session.payment_state == "IN_REVIEW"
    assert [m.role for m in session.history[-2:]] == [LlmRole.USER, LlmRole.ASSISTANT]
    assert session.history[-1].content == texts.RECEIPT_REGISTERED


async def test_agent_receipt_for_a_converted_quote_is_a_possible_duplicate() -> None:
    bot, _ = _agent_bot(call("create_quote", **QUOTE_ARGS), say("Paga con el link."))
    await bot.say("sí, confirmo")
    add_receipt_file(bot)
    bot.register_receipt.error = QuoteAlreadyConvertedError("ya pagada")

    reply = await bot.say("", attachments=[receipt_attachment()])

    assert reply.startswith(texts.RECEIPT_POSSIBLE_DUPLICATE)
    assert bot.attention.reasons == ["DUPLICATE"] and _not_handed_off(bot)
    assert (await _agent_session(bot)).payment_state == "APPROVED"


async def test_agent_client_returning_after_expiry_gets_a_new_quote() -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        call("check_payment"),
        call("create_quote", call_id="call_2", **QUOTE_ARGS),
        say("Tu cotización venció; te preparé una nueva con su link."),
    )
    await bot.say("sí, confirmo")
    first_quote = (await _agent_session(bot)).quote_id
    bot.clock.advance(timedelta(hours=25))
    assert bot.payment_check is not None
    bot.payment_check.results = [
        PaymentCheckResult(PaymentCheckStatus.NOT_FOUND, quote_expired=True)
    ]

    await bot.say("ya pagué")

    assert {"ok": False, "error": "quote_expired"} in _tool_results(model)
    session = await _agent_session(bot)
    assert session.quote_id != first_quote
    assert "pref_id=pref-2" in bot.sent[-2]
    assert "11/10/2026 11:00 (hora de Lima)" in bot.sent[-2]
    assert bot.quotes.get_quote(UUID(first_quote or "")).status is QuoteStatus.PAYMENT_STARTED


async def test_agent_prompt_describes_the_link_and_the_manual_path() -> None:
    bot, model = _agent_bot(say("Hola"))
    await bot.say("hola")
    prompt = model.calls[0].system_prompt
    assert "check_payment" in prompt and "quote_expired" in prompt
    assert "Nunca intentes reabrir ni cobrar la cotización vencida" in prompt
    pay = next(tool for tool in model.calls[0].tools if tool.name == "pay_advance")
    assert "Yape, Plin or bank transfer" in pay.description


# --- La sesión se corrige con el estado guardado del adelanto -------------------------------------


async def test_menu_waiting_session_moves_to_approved_when_the_payment_is_stored() -> None:
    """El aviso de la sesión se perdió tras el commit: el siguiente mensaje lo corrige."""

    bot = _menu_bot()
    await _quoted(bot)
    quote_id = UUID((await _menu_session(bot)).quote_id or "")
    bot.advances.verified.add(quote_id)

    assert await bot.say("hola") == texts.PAYMENT_APPROVED_FOLLOW_UP
    assert (await _menu_session(bot)).step is BotStep.PAYMENT_APPROVED


async def test_menu_waiting_session_moves_to_review_and_then_to_approved() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    quote_id = UUID((await _menu_session(bot)).quote_id or "")
    bot.advances.active[quote_id] = PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL

    assert await bot.say("hola") == texts.PAYMENT_IN_REVIEW_FOLLOW_UP
    # El encargado aprueba el pago: el siguiente mensaje ya lo ve aprobado.
    bot.advances.active.clear()
    bot.advances.verified.add(quote_id)
    assert await bot.say("¿novedades?") == texts.PAYMENT_APPROVED_FOLLOW_UP


async def test_menu_a_refund_pending_advance_alone_changes_nothing() -> None:
    bot = _menu_bot()
    await _quoted(bot)
    quote_id = UUID((await _menu_session(bot)).quote_id or "")
    bot.advances.active[quote_id] = PaymentValidationStatus.REFUND_PENDING
    assert "pref_id=pref-1" in await bot.say("hola")


async def test_agent_session_learns_the_stored_approval_once() -> None:
    bot, model = _agent_bot(
        call("create_quote", **QUOTE_ARGS),
        say("Paga con el link."),
        say("¡Qué bueno!"),
        say("De nada."),
    )
    await bot.say("sí, confirmo")
    quote_id = UUID((await _agent_session(bot)).quote_id or "")
    bot.advances.verified.add(quote_id)

    await bot.say("hola")
    await bot.say("gracias")

    notes = [m for m in model.calls[-1].messages if m.content == texts.PAYMENT_APPROVED]
    assert len(notes) == 1
    assert (await _agent_session(bot)).payment_state == "APPROVED"
