"""PAYMENT_ATTENTION_HANDOFF: los avisos de pago derivan a un encargado mientras el panel no
escuche ``payment.attention_required`` (revisión del PR #64).

Con la bandera en true cada aviso también deriva (motivo ``PAYMENT_RECEIPT``, con la nota del
caso en el resumen), como en develop; con false se mantiene la fase 7: solo el aviso SSE y el bot
sigue. Con Mercado Pago desactivado y la bandera en true, el flujo del comprobante es idéntico al
de develop (``develop_receipt_flow.json``).
"""

import json
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.application.dtos.messaging_dto import ConversationStatus
from app.application.dtos.payment_attention_dto import PaymentAttentionReason
from app.application.dtos.payment_link_dto import (
    NoLinkReason,
    PaymentCheckResult,
    PaymentCheckStatus,
)
from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot import bot_payments as payments
from app.application.use_cases.bot.bot_handoff import BotHandoffRecorder
from app.application.use_cases.bot.payment_notifications import BotPaymentNotifier
from app.core.config import Settings
from app.domain.entities.conversation_link import HandoffReason
from app.domain.entities.payment import ManualReviewReason
from app.domain.exceptions.quote_exceptions import QuoteAlreadyConvertedError
from app.domain.exceptions.resource_exceptions import ResourceInUseError
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    BotHarness,
    FakeInboxLookup,
    add_receipt_file,
    receipt_attachment,
)
from tests.application.receipt_flow_scenario import run_all
from tests.application.test_conversation_agent import QUOTE_ARGS

DEVELOP_FLOW = Path(__file__).with_name("develop_receipt_flow.json")


# --- Arnés -------------------------------------------------------------------------------------


async def _paid_menu(handoff: bool, *, payments_on: bool = False) -> BotHarness:
    """Motor de menús con el pago iniciado (sin link: datos de Yape) y listo para el comprobante."""

    bot = BotHarness(payments=payments_on, payment_handoff=handoff)
    if payments_on:
        assert bot.payment_link is not None
        bot.payment_link.reason = NoLinkReason.GATEWAY_DISABLED
    await bot.run(*HAPPY_PATH, "1")
    return bot


async def _paid_agent(handoff: bool) -> BotHarness:
    model = ScriptedLanguageModel(
        [call("create_quote", **QUOTE_ARGS), say("Cotizado."), call("pay_advance"), say("Ok.")]
    )
    bot = BotHarness(model=model, payment_handoff=handoff)
    await bot.run("confirmo", "pagar")
    return bot


async def _paid(engine: str, handoff: bool) -> BotHarness:
    return await (_paid_menu(handoff) if engine == "menu" else _paid_agent(handoff))


def _summary(bot: BotHarness) -> str:
    link = bot.links.links[CONVERSATION_ID]
    assert link.handoff_reason is HandoffReason.PAYMENT_RECEIPT
    return link.handoff_summary or ""


async def _assert_handed_off(bot: BotHarness, note: str) -> None:
    assert bot.messaging.statuses == [(CONVERSATION_ID, ConversationStatus.HUMAN)]
    assert _summary(bot).endswith(note)
    assert await bot.sessions.get(CONVERSATION_ID) is None


async def _assert_kept(bot: BotHarness) -> None:
    link = bot.links.links.get(CONVERSATION_ID)
    assert bot.messaging.statuses == []
    assert link is None or link.handoff_reason is None
    assert await bot.sessions.get(CONVERSATION_ID) is not None


ENGINES = ["menu", "agent"]


# --- Configuración -----------------------------------------------------------------------------


def test_the_flag_defaults_to_true_and_is_documented(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PAYMENT_ATTENTION_HANDOFF", raising=False)
    assert Settings(_env_file=None, secret_key="s" * 40).payment_attention_handoff is True  # type: ignore[call-arg]
    monkeypatch.setenv("PAYMENT_ATTENTION_HANDOFF", "false")
    assert Settings(_env_file=None, secret_key="s" * 40).payment_attention_handoff is False  # type: ignore[call-arg]
    example = Path(__file__).parents[2].joinpath(".env.example").read_text(encoding="utf-8")
    assert "PAYMENT_ATTENTION_HANDOFF=true" in example


# --- Igual que develop con Mercado Pago desactivado ------------------------------------------


async def test_with_mercado_pago_off_the_receipt_flow_matches_develop() -> None:
    expected = json.loads(DEVELOP_FLOW.read_text(encoding="utf-8"))
    assert await run_all() == expected


@pytest.mark.parametrize("engine", ENGINES)
async def test_with_mercado_pago_off_the_receipt_also_publishes_the_attention(
    engine: str,
) -> None:
    bot = await _paid(engine, handoff=True)
    add_receipt_file(bot)

    await bot.say("", attachments=(receipt_attachment(),))

    (notice,) = bot.attention.notices
    assert notice.reason is PaymentAttentionReason.RECEIPT_RECEIVED
    assert notice.payment_id == bot.register_receipt.payment_ids[0]
    assert notice.conversation_id == CONVERSATION_ID


# --- Comprobante -------------------------------------------------------------------------------


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("handoff", [True, False])
async def test_a_registered_receipt_hands_off_only_with_the_flag(
    engine: str, handoff: bool
) -> None:
    bot = await _paid(engine, handoff)
    add_receipt_file(bot)

    reply = await bot.say("", attachments=(receipt_attachment(),))

    assert reply == texts.RECEIPT_REGISTERED
    assert len(bot.register_receipt.registered) == 1
    assert bot.attention.reasons == ["RECEIPT_RECEIVED"]
    if handoff:
        await _assert_handed_off(bot, "Comprobante de pago recibido")
    else:
        await _assert_kept(bot)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("handoff", [True, False])
async def test_a_receipt_for_a_paid_quote_hands_off_only_with_the_flag(
    engine: str, handoff: bool
) -> None:
    bot = await _paid(engine, handoff)
    bot.register_receipt.error = QuoteAlreadyConvertedError("ya pagada")
    add_receipt_file(bot)

    reply = await bot.say("", attachments=(receipt_attachment(),))

    assert reply == texts.RECEIPT_POSSIBLE_DUPLICATE
    assert bot.attention.reasons == ["DUPLICATE"]
    if handoff:
        await _assert_handed_off(bot, payments.attention_note(PaymentAttentionReason.DUPLICATE))
    else:
        await _assert_kept(bot)


@pytest.mark.parametrize("engine", ENGINES)
async def test_a_receipt_while_another_is_pending_hands_off_with_the_flag(engine: str) -> None:
    bot = await _paid(engine, handoff=True)
    bot.register_receipt.error = ResourceInUseError("ya hay un adelanto")
    add_receipt_file(bot)

    reply = await bot.say("", attachments=(receipt_attachment(),))

    assert reply == texts.RECEIPT_ALREADY_IN_REVIEW
    await _assert_handed_off(bot, "Comprobante de pago recibido")


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("handoff", [True, False])
async def test_an_unsaved_receipt_always_hands_off(engine: str, handoff: bool) -> None:
    bot = await _paid(engine, handoff)
    bot.messaging.download_error = None  # el adjunto no existe: ResourceNotFoundError

    assert await bot.say("", attachments=(receipt_attachment(),)) == texts.RECEIPT_NOT_SAVED

    await _assert_handed_off(bot, "No se pudo descargar el adjunto del comprobante")
    assert bot.attention.reasons == ["RECEIPT_RECEIVED"]


# --- Link que no se pudo crear -----------------------------------------------------------------


@pytest.mark.parametrize("handoff", [True, False])
@pytest.mark.parametrize(
    ("reason", "attention"),
    [
        (NoLinkReason.GATEWAY_UNAVAILABLE, PaymentAttentionReason.LINK_FAILED),
        (NoLinkReason.VALIDITY_TOO_SHORT, PaymentAttentionReason.LINK_TOO_SHORT),
    ],
)
async def test_menu_link_failure_hands_off_only_with_the_flag(
    handoff: bool, reason: NoLinkReason, attention: PaymentAttentionReason
) -> None:
    bot = BotHarness(payments=True, payment_handoff=handoff)
    assert bot.payment_link is not None
    bot.payment_link.reason = reason

    await bot.run(*HAPPY_PATH)

    # Resumen y datos de Yape salen igual; la derivación se suma después.
    assert any(texts.PAYMENT_LINK_UNAVAILABLE in body for body in bot.sent)
    assert bot.attention.reasons == [attention.value]
    if handoff:
        assert bot.sent[-1] == texts.PAYMENT_ATTENTION_HANDOFF
        await _assert_handed_off(bot, payments.attention_note(attention))
    else:
        await _assert_kept(bot)


@pytest.mark.parametrize("handoff", [True, False])
async def test_agent_link_failure_hands_off_only_with_the_flag(handoff: bool) -> None:
    model = ScriptedLanguageModel(
        [call("create_quote", **QUOTE_ARGS), say("Envía la captura cuando pagues.")]
    )
    bot = BotHarness(model=model, payments=True, payment_handoff=handoff)
    assert bot.payment_link is not None
    bot.payment_link.reason = NoLinkReason.GATEWAY_UNAVAILABLE

    await bot.say("sí, confirmo")

    assert bot.sent[0].startswith("Este es el resumen")
    assert bot.sent[1].startswith(texts.PAYMENT_LINK_UNAVAILABLE)
    assert bot.attention.reasons == ["LINK_FAILED"]
    if handoff:
        assert bot.sent[-1] == texts.PAYMENT_ATTENTION_HANDOFF
        await _assert_handed_off(bot, payments.attention_note(PaymentAttentionReason.LINK_FAILED))
    else:
        assert bot.sent[-1] == "Envía la captura cuando pagues."
        await _assert_kept(bot)


# --- "Ya pagué" --------------------------------------------------------------------------------


async def _menu_with_link(handoff: bool) -> BotHarness:
    bot = BotHarness(payments=True, payment_handoff=handoff)
    await bot.run(*HAPPY_PATH)
    return bot


async def _agent_with_link(handoff: bool) -> BotHarness:
    model = ScriptedLanguageModel(
        [
            call("create_quote", **QUOTE_ARGS),
            say("Paga con el link."),
            call("check_payment"),
            say("Listo."),
            call("check_payment"),
            say("Listo."),
        ]
    )
    bot = BotHarness(model=model, payments=True, payment_handoff=handoff)
    await bot.say("sí, confirmo")
    return bot


async def _with_link(engine: str, handoff: bool) -> BotHarness:
    return await (_menu_with_link(handoff) if engine == "menu" else _agent_with_link(handoff))


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("handoff", [True, False])
@pytest.mark.parametrize(
    ("status", "note"),
    [
        (PaymentCheckStatus.CONFIRMING, payments.CHECK_IN_REVIEW_NOTE),
        (
            PaymentCheckStatus.DUPLICATE,
            payments.attention_note(PaymentAttentionReason.DUPLICATE),
        ),
    ],
)
async def test_already_paid_in_review_hands_off_only_with_the_flag(
    engine: str, handoff: bool, status: PaymentCheckStatus, note: str
) -> None:
    bot = await _with_link(engine, handoff)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(status, client_notified=True)]

    await bot.say("ya pagué")

    if handoff:
        assert bot.sent[-1] == texts.PAYMENT_ATTENTION_HANDOFF
        await _assert_handed_off(bot, note)
    else:
        await _assert_kept(bot)


@pytest.mark.parametrize("engine", ENGINES)
async def test_already_paid_for_a_payment_already_in_review_does_not_hand_off_again(
    engine: str,
) -> None:
    bot = await _with_link(engine, handoff=True)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.CONFIRMING, repeated=True)]

    await bot.say("ya pagué")

    await _assert_kept(bot)


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize("handoff", [True, False])
async def test_insisting_without_a_payment_hands_off_with_both_values(
    engine: str, handoff: bool
) -> None:
    bot = await _with_link(engine, handoff)

    await bot.say("ya pagué")
    await _assert_kept(bot)
    await bot.say("ya pagué")

    await _assert_handed_off(bot, payments.PAYMENT_NOT_FOUND_NOTE)
    assert bot.attention.reasons == ["PAYMENT_NOT_FOUND", "PAYMENT_NOT_FOUND"]


# --- Pagos que llegan por webhook o cron -------------------------------------------------------


def _notifier(bot: BotHarness, handoff: bool) -> BotPaymentNotifier:
    return BotPaymentNotifier(
        unit_of_work=bot._unit_of_work,
        sessions=bot.sessions,
        messaging=bot.messaging,  # type: ignore[arg-type]
        handoffs=BotHandoffRecorder(
            links=bot.handoff_link_uow,
            lookup=FakeInboxLookup(),
            messaging=bot.messaging,  # type: ignore[arg-type]
            publisher=bot.publisher,
            clock=bot.clock,
        ),
        payment_handoff=handoff,
    )


async def _quote_of(bot: BotHarness) -> UUID:
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    return UUID(str(stored["quote_id"]))


def _outcome(status: ProcessStatus, quote_id: UUID, **changes: Any) -> ProcessOutcome:
    return ProcessOutcome(
        status=status,
        mp_payment_id="123",
        quote_id=quote_id,
        payment_id=uuid4(),
        **changes,
    )


@pytest.mark.parametrize("engine", ENGINES)
@pytest.mark.parametrize(
    ("status", "changes", "reason"),
    [
        (
            ProcessStatus.MANUAL_REVIEW,
            {"review_reason": ManualReviewReason.OVERBOOKED},
            PaymentAttentionReason.OVERBOOKED,
        ),
        (
            ProcessStatus.MANUAL_REVIEW,
            {"review_reason": ManualReviewReason.CONFLICT},
            PaymentAttentionReason.CONFLICT,
        ),
        (
            ProcessStatus.MANUAL_REVIEW,
            {"review_reason": ManualReviewReason.MISMATCH},
            PaymentAttentionReason.MISMATCH,
        ),
        (
            ProcessStatus.MANUAL_REVIEW,
            {"review_reason": ManualReviewReason.LATE_APPROVAL},
            PaymentAttentionReason.LATE_APPROVAL,
        ),
        (ProcessStatus.DUPLICATE, {}, PaymentAttentionReason.DUPLICATE),
        (
            ProcessStatus.VERIFIED,
            {"contract_issued": False},
            PaymentAttentionReason.CONTRACT_FAILED,
        ),
    ],
)
async def test_webhook_or_cron_payments_hand_off_with_the_flag(
    engine: str, status: ProcessStatus, changes: dict[str, Any], reason: PaymentAttentionReason
) -> None:
    bot = await _with_link(engine, handoff=True)
    quote_id = await _quote_of(bot)
    before = list(bot.sent)

    await _notifier(bot, True).notify_outcome(_outcome(status, quote_id, **changes))

    # El cliente ya recibió su mensaje por el outbox del pago: no se le envía otro.
    assert bot.sent == before
    await _assert_handed_off(bot, payments.attention_note(reason))
    handoffs = [e for e in bot.publisher.events if e.event.value == "handoff.requested"]
    assert len(handoffs) == 1


@pytest.mark.parametrize("engine", ENGINES)
async def test_an_approved_payment_with_its_contract_does_not_hand_off(engine: str) -> None:
    bot = await _with_link(engine, handoff=True)
    quote_id = await _quote_of(bot)

    await _notifier(bot, True).notify_outcome(
        _outcome(ProcessStatus.VERIFIED, quote_id, contract_issued=True)
    )

    await _assert_kept(bot)


@pytest.mark.parametrize("engine", ENGINES)
async def test_without_the_flag_webhook_payments_only_move_the_session(engine: str) -> None:
    bot = await _with_link(engine, handoff=False)
    quote_id = await _quote_of(bot)

    await _notifier(bot, False).notify_outcome(
        _outcome(ProcessStatus.MANUAL_REVIEW, quote_id, review_reason=ManualReviewReason.CONFLICT)
    )

    await _assert_kept(bot)


async def test_a_reprocessed_payment_does_not_hand_off() -> None:
    bot = await _with_link("menu", handoff=True)
    quote_id = await _quote_of(bot)

    await _notifier(bot, True).notify_outcome(
        ProcessOutcome(ProcessStatus.ALREADY_PROCESSED, "123", quote_id=quote_id)
    )

    await _assert_kept(bot)


async def test_a_failed_status_change_does_not_record_the_handoff() -> None:
    bot = await _with_link("menu", handoff=True)
    quote_id = await _quote_of(bot)
    bot.messaging.fail = True

    await _notifier(bot, True).notify_outcome(_outcome(ProcessStatus.DUPLICATE, quote_id))

    link = bot.links.links.get(CONVERSATION_ID)
    assert link is None or link.handoff_reason is None
