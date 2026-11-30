"""BotPaymentNotifier: el cliente recibe la respuesta cuando su pago llega por webhook o cron."""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from structlog.testing import capture_logs

from app.application.dtos.messaging_dto import ConversationStatus
from app.application.dtos.payment_link_dto import PaymentCheckResult, PaymentCheckStatus
from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot import bot_payments as payments
from app.application.use_cases.bot.agent_session import AgentSession
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.application.use_cases.bot.payment_notifications import BotPaymentNotifier
from app.domain.entities.conversation_link import ConversationLink, HandoffReason
from app.domain.entities.payment import PaymentValidationStatus
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    PHONE,
    BotHarness,
    FakeLock,
)
from tests.application.test_conversation_agent import QUOTE_ARGS


def _notifier(bot: BotHarness, *, lock: FakeLock | None = None) -> BotPaymentNotifier:
    return BotPaymentNotifier(
        unit_of_work=bot._unit_of_work,
        sessions=bot.sessions,
        messaging=bot.messaging,  # type: ignore[arg-type]
        handoffs=bot.use_case._handoffs,
        lock=lock,
    )


def _outcome(status: ProcessStatus, quote_id: UUID, **changes: object) -> ProcessOutcome:
    values: dict = {"status": status, "mp_payment_id": "123", "quote_id": quote_id}
    values.update(changes)
    return ProcessOutcome(**values)


async def _menu_quote(bot: BotHarness) -> UUID:
    await bot.run(*HAPPY_PATH)
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    return UUID(str(stored["quote_id"]))


async def _menu_session(bot: BotHarness) -> BotSession:
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    session = BotSession.from_dict(stored)
    assert session is not None
    return session


def _count(bot: BotHarness, text: str) -> int:
    return sum(1 for body in bot.sent if body == text)


async def test_an_approved_payment_from_the_webhook_reaches_the_client() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)

    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))

    assert bot.sent[-1] == texts.PAYMENT_APPROVED
    (message,) = [m for m in bot.outbox.messages.values() if m.payload == {"body": bot.sent[-1]}]
    assert message.recipient == PHONE
    assert (await _menu_session(bot)).step is BotStep.PAYMENT_APPROVED
    assert bot.messaging.statuses == []


async def test_already_paid_after_the_cron_does_not_repeat_the_approval() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))

    # El mismo pago entra después por "ya pagué": el proceso responde ALREADY_PROCESSED.
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.ALREADY_APPROVED)]
    reply = await bot.say("ya pagué")

    assert reply == texts.PAYMENT_APPROVED_FOLLOW_UP
    assert _count(bot, texts.PAYMENT_APPROVED) == 1


async def test_already_paid_while_waiting_and_then_the_cron_sends_nothing_more() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.APPROVED)]
    assert await bot.say("ya pagué") == texts.PAYMENT_APPROVED
    before = list(bot.sent)

    # El cron procesa el mismo pago después: ALREADY_PROCESSED no avisa.
    await _notifier(bot).notify_outcome(
        _outcome(
            ProcessStatus.ALREADY_PROCESSED,
            quote_id,
            payment_status=PaymentValidationStatus.VERIFIED,
        )
    )

    assert bot.sent == before
    assert _count(bot, texts.PAYMENT_APPROVED) == 1


@pytest.mark.parametrize(
    "status",
    [
        ProcessStatus.ALREADY_PROCESSED,
        ProcessStatus.NOT_APPROVED,
        ProcessStatus.NOT_FOUND,
        ProcessStatus.GATEWAY_UNAVAILABLE,
    ],
)
async def test_outcomes_that_registered_nothing_send_nothing(status: ProcessStatus) -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    before = list(bot.sent)
    await _notifier(bot).notify_outcome(_outcome(status, quote_id))
    assert bot.sent == before


@pytest.mark.parametrize(
    ("status", "reply", "note"),
    [
        (ProcessStatus.MANUAL_REVIEW, texts.PAYMENT_CONFIRMING, payments.PAYMENT_REVIEW_NOTE),
        (ProcessStatus.DUPLICATE, texts.PAYMENT_DUPLICATE_HANDOFF, payments.PAYMENT_DUPLICATE_NOTE),
    ],
)
async def test_payments_for_review_hand_the_conversation_off(
    status: ProcessStatus, reply: str, note: str
) -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)

    await _notifier(bot).notify_outcome(_outcome(status, quote_id))

    assert bot.sent[-1] == reply
    assert bot.messaging.statuses == [(CONVERSATION_ID, ConversationStatus.HUMAN)]
    link = bot.links.links[CONVERSATION_ID]
    assert link.handoff_reason is HandoffReason.PAYMENT_RECEIPT
    assert note in (link.handoff_summary or "")
    assert await bot.sessions.get(CONVERSATION_ID) is None


async def test_the_handoff_survives_a_gateway_failure() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    bot.messaging.fail = True
    with capture_logs() as logs:
        await _notifier(bot).notify_outcome(_outcome(ProcessStatus.MANUAL_REVIEW, quote_id))
    assert bot.sent[-1] == texts.PAYMENT_CONFIRMING
    assert any(e["event"] == "payment_notice_handoff_status_failed" for e in logs)


async def test_the_agent_session_learns_about_the_approval() -> None:
    model = ScriptedLanguageModel([call("create_quote", **QUOTE_ARGS), say("Paga con el link.")])
    bot = BotHarness(model=model, payments=True)
    await bot.say("sí, confirmo")
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    quote_id = UUID(str(stored["quote_id"]))

    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))

    session = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert session is not None
    assert session.history[-1].content == texts.PAYMENT_APPROVED
    assert bot.sent[-1] == texts.PAYMENT_APPROVED


async def test_a_voided_link_offers_another_date_to_the_menu_client() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)

    await _notifier(bot).notify_voided_links([quote_id])

    notice = bot.sent[-1]
    assert notice.startswith(texts.PAYMENT_LINK_VOIDED_OPTIONS)
    assert f"1. {texts.OTHER_DATE}" in notice and f"2. {texts.TALK_TO_A_PERSON}" in notice
    session = await _menu_session(bot)
    assert session.step is BotStep.ALTERNATIVES and session.payment_link_url is None
    # Elegir otra fecha conserva el resto de los datos de la cotización.
    assert texts.prompt(BotSession(step=BotStep.DATE)) in await bot.say("1")


async def test_a_voided_link_is_told_to_the_agent_client() -> None:
    model = ScriptedLanguageModel([call("create_quote", **QUOTE_ARGS), say("Paga con el link.")])
    bot = BotHarness(model=model, payments=True)
    await bot.say("sí, confirmo")
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    quote_id = UUID(str(stored["quote_id"]))

    await _notifier(bot).notify_outcome(
        _outcome(ProcessStatus.VERIFIED, uuid4(), voided_quote_ids=(quote_id,))
    )

    assert bot.sent[-1] == texts.PAYMENT_LINK_VOIDED
    session = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert session is not None and session.payment_started is False
    assert session.history[-1].content == texts.PAYMENT_LINK_VOIDED


async def test_without_a_conversation_nothing_is_sent() -> None:
    bot = BotHarness(payments=True)
    with capture_logs() as logs:
        await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, uuid4()))
    assert bot.sent == []
    assert logs[0]["event"] == "payment_notice_skipped"


async def test_a_conversation_without_client_is_skipped() -> None:
    bot = BotHarness(payments=True)
    quote_id = uuid4()
    link = ConversationLink.create(
        chatwoot_conversation_id=99, client_id=None, now=datetime.now(UTC)
    )
    link.link_quote(quote_id, at=datetime.now(UTC))
    bot.links.put(link)
    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))
    assert bot.sent == []


async def test_failures_are_logged_and_never_raised() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    bot.link_uow.fail = True
    with capture_logs() as logs:
        await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))
    assert logs[0]["event"] == "payment_notice_failed"


async def test_it_takes_the_conversation_lock_and_still_sends_if_busy() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    lock = FakeLock()
    await _notifier(bot, lock=lock).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))
    assert lock.events == ["acquire", "release"]

    busy = FakeLock(available=False)
    with capture_logs() as logs:
        await _notifier(bot, lock=busy).notify_voided_links([quote_id])
    assert busy.events == ["denied"]
    assert any(e["event"] == "payment_notice_conversation_busy" for e in logs)
    assert bot.sent[-1].startswith(texts.PAYMENT_LINK_VOIDED_OPTIONS)
