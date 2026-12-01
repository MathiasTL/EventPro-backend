"""Comprobante de pago por WhatsApp en ambos motores: registro, aviso al encargado y errores.

Desde la fase 7 un comprobante no deriva (spec 10, 4.5): el encargado recibe
``payment.attention_required`` y el bot sigue en la conversación.
"""

from datetime import date
from typing import Any
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from app.application.dtos.language_model_dto import LlmReply
from app.application.dtos.messaging_dto import ConversationStatus, MessageAttachment
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.agent_prompt import build_system_prompt
from app.application.use_cases.bot.bot_handoff import map_reason, receipt_summary
from app.application.use_cases.bot.payment_receipt import (
    RECEIPT_DOWNLOAD_FAILED_NOTE,
    RECEIPT_STORAGE_FAILED_NOTE,
    first_receipt_attachment,
)
from app.domain.entities.conversation_link import ConversationLink, HandoffReason
from app.domain.exceptions.messaging_exceptions import MessagingUnavailableError
from app.domain.exceptions.resource_exceptions import ResourceInUseError
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    INVALID_RECEIPT,
    MAX_RECEIPT_BYTES,
    BotHarness,
    add_receipt_file,
    receipt_attachment,
)
from tests.application.test_conversation_agent import QUOTE_ARGS


async def _menu_bot() -> BotHarness:
    """Cliente del motor de menús que ya inició el pago y debe enviar su comprobante."""

    bot = BotHarness()
    await bot.run(*HAPPY_PATH, "1")
    return bot


async def _agent_bot() -> BotHarness:
    model = ScriptedLanguageModel(
        [
            call("create_quote", **QUOTE_ARGS),
            say("Cotizado."),
            call("pay_advance"),
            say("Envía tu comprobante."),
        ]
    )
    bot = BotHarness(model=model)
    await bot.run("confirmo", "pagar")
    return bot


@pytest.fixture(params=["menu", "agent"])
async def paid_bot(request: pytest.FixtureRequest) -> BotHarness:
    return await (_menu_bot() if request.param == "menu" else _agent_bot())


def _link(bot: BotHarness) -> ConversationLink:
    return bot.links.links[CONVERSATION_ID]


def _quote_id(bot: BotHarness) -> UUID:
    quote_id = _link(bot).quote_id
    assert quote_id is not None
    return quote_id


def _handoffs(bot: BotHarness) -> list[Any]:
    return [e for e in bot.publisher.events if e.event.value == "handoff.requested"]


async def _assert_manager_told_and_bot_kept(bot: BotHarness, payment_id: UUID | None) -> None:
    (notice,) = bot.attention.notices
    assert notice.reason.value == "RECEIPT_RECEIVED"
    assert notice.quote_id == _quote_id(bot)
    assert notice.payment_id == payment_id
    assert notice.conversation_id == CONVERSATION_ID
    assert _handoffs(bot) == []
    assert bot.messaging.statuses == []
    assert _link(bot).handoff_reason is None
    assert await bot.sessions.get(CONVERSATION_ID) is not None


async def _send_receipt(bot: BotHarness, text: str = "") -> str:
    add_receipt_file(bot)
    return await bot.say(text, attachments=(receipt_attachment(),))


# --- Comprobante válido ----------------------------------------------------------------------


async def test_a_valid_receipt_registers_the_advance_and_tells_the_manager(
    paid_bot: BotHarness,
) -> None:
    reply = await _send_receipt(paid_bot)

    assert reply == texts.RECEIPT_REGISTERED
    assert paid_bot.register_receipt.registered == [(_quote_id(paid_bot), "evidence/receipt-1.png")]
    assert paid_bot.storage.stored == {"evidence/receipt-1.png": b"\x89PNG-receipt"}
    await _assert_manager_told_and_bot_kept(paid_bot, paid_bot.register_receipt.payment_ids[0])


async def test_after_the_receipt_the_menu_answers_that_it_is_in_review() -> None:
    bot = await _menu_bot()
    await _send_receipt(bot)
    assert await bot.say("¿ya está?") == texts.PAYMENT_IN_REVIEW_FOLLOW_UP


async def test_asking_for_a_person_after_the_receipt_hands_off() -> None:
    bot = await _menu_bot()
    await _send_receipt(bot)
    assert await bot.say("quiero hablar con un asesor") == texts.HANDOFF_REQUESTED
    assert bot.messaging.statuses == [(CONVERSATION_ID, ConversationStatus.HUMAN)]


async def test_a_receipt_with_a_caption_is_still_a_receipt(paid_bot: BotHarness) -> None:
    await _send_receipt(paid_bot, "aquí está mi pago")

    assert len(paid_bot.register_receipt.registered) == 1
    assert paid_bot.attention.reasons == ["RECEIPT_RECEIVED"]


async def test_a_pdf_receipt_is_accepted_and_the_first_valid_attachment_wins(
    paid_bot: BotHarness,
) -> None:
    add_receipt_file(paid_bot, attachment_id=2)
    audio = receipt_attachment(1, file_type="audio", content_type="audio/ogg")
    pdf = receipt_attachment(2, file_type="file", content_type="application/pdf")

    await paid_bot.say("", attachments=(audio, pdf, receipt_attachment(3)))

    assert len(paid_bot.register_receipt.registered) == 1
    assert paid_bot.attention.reasons == ["RECEIPT_RECEIVED"]


async def test_the_log_of_a_registered_receipt_carries_no_file_or_text(
    paid_bot: BotHarness,
) -> None:
    with capture_logs() as logs:
        await _send_receipt(paid_bot, "texto secreto")

    assert "texto secreto" not in str(logs)
    assert "PNG-receipt" not in str(logs)


# --- Lo que no es un comprobante ---------------------------------------------------------------


async def test_a_message_without_attachment_is_not_a_receipt() -> None:
    bot = await _menu_bot()

    assert await bot.say("") == texts.ALREADY_PAID
    assert bot.register_receipt.registered == []
    assert bot.messaging.statuses == []


async def test_a_text_message_after_paying_still_reaches_the_agent() -> None:
    bot = await _agent_bot()
    model = bot.use_case._agent._model  # type: ignore[union-attr]
    model.steps.append(LlmReply(text="Con gusto."))

    assert await bot.say("¿cuándo me confirman?") == "Con gusto."
    assert bot.register_receipt.registered == []


async def test_the_first_message_of_a_client_with_an_attachment_is_not_a_receipt() -> None:
    bot = BotHarness()
    add_receipt_file(bot)

    reply = await bot.say("", attachments=(receipt_attachment(),))

    assert texts.RECEIPT_REGISTERED not in reply
    assert bot.register_receipt.registered == []


# --- Archivo inválido ----------------------------------------------------------------------------


async def test_an_invalid_file_asks_to_resend_and_registers_nothing(paid_bot: BotHarness) -> None:
    add_receipt_file(paid_bot, data=INVALID_RECEIPT)

    reply = await paid_bot.say("", attachments=(receipt_attachment(),))

    assert reply == texts.RECEIPT_UNREADABLE
    assert paid_bot.register_receipt.registered == []
    assert paid_bot.messaging.statuses == []
    assert _handoffs(paid_bot) == []
    assert paid_bot.attention.notices == []
    # La sesión sigue esperando el comprobante y el siguiente archivo válido se registra.
    await _send_receipt(paid_bot)
    assert len(paid_bot.register_receipt.registered) == 1


async def test_an_oversized_file_is_rejected_without_downloading(paid_bot: BotHarness) -> None:
    paid_bot.messaging.download_error = AssertionError("no debía descargarse")
    big = receipt_attachment(file_size=MAX_RECEIPT_BYTES + 1)

    reply = await paid_bot.say("", attachments=(big,))

    assert reply == texts.RECEIPT_UNREADABLE
    assert paid_bot.register_receipt.registered == []
    assert _handoffs(paid_bot) == []


async def test_an_attachment_that_is_not_an_image_or_pdf_asks_to_resend(
    paid_bot: BotHarness,
) -> None:
    audio = receipt_attachment(file_type="audio", content_type="audio/ogg")

    reply = await paid_bot.say("", attachments=(audio,))

    assert reply == texts.RECEIPT_UNREADABLE
    assert paid_bot.register_receipt.registered == []
    assert _handoffs(paid_bot) == []


# --- Fallas ------------------------------------------------------------------------------------


async def _assert_handed_off_without_payment(bot: BotHarness, note: str) -> None:
    """Nada quedó guardado: se deriva (PAYMENT_RECEIPT, con la nota) y se avisa al encargado."""

    assert bot.register_receipt.registered == []
    assert bot.storage.stored == {}
    assert bot.messaging.statuses == [(CONVERSATION_ID, ConversationStatus.HUMAN)]
    link = _link(bot)
    assert link.handoff_reason is HandoffReason.PAYMENT_RECEIPT
    assert link.handoff_summary is not None and link.handoff_summary.endswith(note)
    assert len(_handoffs(bot)) == 1
    (notice,) = bot.attention.notices
    assert notice.reason.value == "RECEIPT_RECEIVED"
    assert notice.quote_id == _quote_id(bot)
    assert notice.payment_id is None
    assert notice.conversation_id == CONVERSATION_ID
    # La sesión se olvida: la conversación queda en manos de un encargado.
    assert await bot.sessions.get(CONVERSATION_ID) is None


@pytest.mark.parametrize(
    "error",
    [MessagingUnavailableError("caído"), None],
    ids=["MessagingUnavailableError", "ResourceNotFoundError"],
)
async def test_a_failed_download_does_not_claim_the_receipt_was_registered(
    paid_bot: BotHarness, error: Exception | None
) -> None:
    if error is not None:
        paid_bot.messaging.download_error = error
    # Con ``None`` el adjunto no existe en Chatwoot: ``ResourceNotFoundError``.

    reply = await paid_bot.say("", attachments=(receipt_attachment(),))

    assert reply == texts.RECEIPT_NOT_SAVED
    assert texts.RECEIPT_REGISTERED not in reply
    await _assert_handed_off_without_payment(paid_bot, RECEIPT_DOWNLOAD_FAILED_NOTE)


async def test_a_storage_failure_does_not_claim_the_receipt_was_registered(
    paid_bot: BotHarness,
) -> None:
    async def broken_store(**_: Any) -> str:
        raise OSError("disco lleno")

    add_receipt_file(paid_bot)
    paid_bot.storage.store = broken_store  # type: ignore[method-assign]

    with capture_logs() as logs:
        reply = await paid_bot.say("", attachments=(receipt_attachment(),))

    assert reply == texts.RECEIPT_NOT_SAVED
    await _assert_handed_off_without_payment(paid_bot, RECEIPT_STORAGE_FAILED_NOTE)
    assert any(log["event"] == "bot_receipt_storage_failed" for log in logs)


async def test_an_active_advance_is_not_duplicated_but_still_tells_the_manager(
    paid_bot: BotHarness,
) -> None:
    paid_bot.register_receipt.error = ResourceInUseError("ya hay un adelanto")

    reply = await _send_receipt(paid_bot)

    # Este archivo no se registró: la respuesta habla del comprobante que ya está en revisión.
    assert reply == texts.RECEIPT_ALREADY_IN_REVIEW
    assert texts.RECEIPT_REGISTERED not in reply
    assert paid_bot.register_receipt.registered == []
    assert paid_bot.storage.deleted == ["evidence/receipt-1.png"]
    await _assert_manager_told_and_bot_kept(paid_bot, None)


async def test_a_database_failure_deletes_the_stored_file_and_follows_the_error_path(
    paid_bot: BotHarness,
) -> None:
    paid_bot.register_receipt.error = RuntimeError("base de datos caída")

    reply = await _send_receipt(paid_bot)

    assert reply == texts.HANDOFF_ERROR
    assert paid_bot.storage.deleted == ["evidence/receipt-1.png"]
    assert paid_bot.storage.stored == {}
    assert _link(paid_bot).handoff_reason is HandoffReason.BOT_ERROR


async def test_a_failed_cleanup_does_not_hide_the_original_error(paid_bot: BotHarness) -> None:
    async def broken_delete(evidence_path: str) -> None:
        raise OSError("disco")

    paid_bot.storage.delete = broken_delete  # type: ignore[method-assign]
    paid_bot.register_receipt.error = RuntimeError("base de datos caída")

    reply = await _send_receipt(paid_bot)

    assert reply == texts.HANDOFF_ERROR
    assert _link(paid_bot).handoff_reason is HandoffReason.BOT_ERROR


# --- Piezas --------------------------------------------------------------------------------------


def test_the_new_reason_maps_to_payment_receipt() -> None:
    assert map_reason("payment_receipt") is HandoffReason.PAYMENT_RECEIPT
    assert map_reason("desconocido") is HandoffReason.BOT_ERROR


def test_the_receipt_summary_extends_or_replaces_the_session_summary() -> None:
    assert (
        receipt_summary("Cotización abc: Lima")
        == "Cotización abc: Lima. Comprobante de pago recibido"
    )
    assert receipt_summary(None) == "Comprobante de pago recibido"


@pytest.mark.parametrize(
    ("attachment", "accepted"),
    [
        (MessageAttachment(1, "image", "image/jpeg"), True),
        (MessageAttachment(1, "file", "application/pdf"), True),
        (MessageAttachment(1, "file", None, extension="pdf"), True),
        (MessageAttachment(1, "image", None), True),
        (MessageAttachment(1, "audio", "audio/ogg"), False),
        (MessageAttachment(1, "file", "application/zip"), False),
    ],
)
def test_only_images_and_pdfs_are_candidates(attachment: MessageAttachment, accepted: bool) -> None:
    assert (first_receipt_attachment([attachment]) is not None) is accepted


def test_the_agent_is_told_not_to_claim_a_receipt_it_did_not_register() -> None:
    """Fuera del flujo de pago el adjunto llega al modelo: no debe confirmar nada por su cuenta."""

    prompt = build_system_prompt(date(2026, 12, 1))
    assert "Los comprobantes los registra el sistema, no tú." in prompt
    assert "nunca digas que recibiste, guardaste o registraste un comprobante" in prompt.replace(
        "\n", " "
    )
