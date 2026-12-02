"""BotPaymentNotifier: la sesión del bot cuando el pago llega por webhook o cron (fases 6 y 7).

El mensaje al pagador ya salió en la transacción del pago; el notificador solo deja la sesión en
el paso correcto y avisa a los clientes de los links anulados. Sin PAYMENT_ATTENTION_HANDOFF
nunca deriva (con la bandera: ``test_payment_attention_handoff.py``).
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from structlog.testing import capture_logs

from app.application.dtos.payment_link_dto import PaymentCheckResult, PaymentCheckStatus
from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.agent_session import AgentSession
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.application.use_cases.bot.payment_notifications import BotPaymentNotifier
from app.domain.entities.conversation_link import ConversationLink
from app.domain.entities.payment import PaymentValidationStatus
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    BotHarness,
    FakeLock,
)
from tests.application.test_conversation_agent import QUOTE_ARGS


def _notifier(bot: BotHarness, *, lock: FakeLock | None = None) -> BotPaymentNotifier:
    return BotPaymentNotifier(unit_of_work=bot._unit_of_work, sessions=bot.sessions, lock=lock)


def _outcome(status: ProcessStatus, quote_id: UUID, **changes: object) -> ProcessOutcome:
    values: dict = {
        "status": status,
        "mp_payment_id": "123",
        "quote_id": quote_id,
        "payment_id": uuid4(),
    }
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


async def _agent_quote(bot: BotHarness) -> UUID:
    await bot.say("sí, confirmo")
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    return UUID(str(stored["quote_id"]))


def _agent_bot() -> BotHarness:
    model = ScriptedLanguageModel([call("create_quote", **QUOTE_ARGS), say("Paga con el link.")])
    return BotHarness(model=model, payments=True)


@pytest.mark.parametrize(
    ("status", "step"),
    [
        (ProcessStatus.VERIFIED, BotStep.PAYMENT_APPROVED),
        (ProcessStatus.DUPLICATE, BotStep.PAYMENT_APPROVED),
        (ProcessStatus.MANUAL_REVIEW, BotStep.PAYMENT_IN_REVIEW),
    ],
)
async def test_the_menu_session_moves_to_the_right_step_without_sending(
    status: ProcessStatus, step: BotStep
) -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    before = list(bot.sent)

    await _notifier(bot).notify_outcome(_outcome(status, quote_id))

    # El mensaje salió con el pago (misma transacción); aquí no se envía nada.
    assert bot.sent == before
    assert (await _menu_session(bot)).step is step
    assert bot.messaging.statuses == []


async def test_already_paid_after_the_cron_does_not_repeat_the_approval() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))

    assert await bot.say("ya pagué") == texts.PAYMENT_APPROVED_FOLLOW_UP
    assert texts.PAYMENT_APPROVED not in bot.sent


async def test_already_paid_while_waiting_and_then_the_cron_changes_nothing() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    assert bot.payment_check is not None
    bot.payment_check.results = [PaymentCheckResult(PaymentCheckStatus.APPROVED)]
    assert await bot.say("ya pagué") == texts.PAYMENT_APPROVED
    before = list(bot.sent)

    await _notifier(bot).notify_outcome(
        _outcome(
            ProcessStatus.ALREADY_PROCESSED,
            quote_id,
            payment_status=PaymentValidationStatus.VERIFIED,
        )
    )

    assert bot.sent == before
    assert (await _menu_session(bot)).step is BotStep.PAYMENT_APPROVED


@pytest.mark.parametrize(
    "status",
    [
        ProcessStatus.ALREADY_PROCESSED,
        ProcessStatus.NOT_APPROVED,
        ProcessStatus.NOT_FOUND,
        ProcessStatus.GATEWAY_UNAVAILABLE,
    ],
)
async def test_outcomes_that_registered_nothing_change_nothing(status: ProcessStatus) -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    await _notifier(bot).notify_outcome(_outcome(status, quote_id))
    assert (await _menu_session(bot)).step is BotStep.AWAITING_PAYMENT


async def test_a_payment_that_could_not_be_recorded_does_not_move_the_session() -> None:
    """Moneda distinta de PEN: revisión manual sin pago guardado (no hay id)."""

    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    await _notifier(bot).notify_outcome(
        _outcome(ProcessStatus.MANUAL_REVIEW, quote_id, payment_id=None)
    )
    assert (await _menu_session(bot)).step is BotStep.AWAITING_PAYMENT


async def test_the_session_of_another_quote_is_left_alone() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    session = await _menu_session(bot)
    session.quote_id = str(uuid4())
    await bot.sessions.save(CONVERSATION_ID, session.to_dict())

    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))

    assert (await _menu_session(bot)).step is BotStep.AWAITING_PAYMENT


async def test_the_agent_session_learns_about_the_approval_once() -> None:
    bot = _agent_bot()
    quote_id = await _agent_quote(bot)

    for _ in range(2):
        await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))

    session = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert session is not None
    assert session.payment_state == "APPROVED"
    notes = [m for m in session.history if m.content == texts.PAYMENT_APPROVED]
    assert len(notes) == 1
    assert texts.PAYMENT_APPROVED not in bot.sent


async def test_the_agent_session_learns_about_the_review() -> None:
    bot = _agent_bot()
    quote_id = await _agent_quote(bot)

    await _notifier(bot).notify_outcome(_outcome(ProcessStatus.MANUAL_REVIEW, quote_id))

    session = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert session is not None
    assert session.payment_state == "IN_REVIEW"
    assert session.history[-1].content == texts.PAYMENT_CONFIRMING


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
    bot = _agent_bot()
    quote_id = await _agent_quote(bot)

    await _notifier(bot).notify_outcome(
        _outcome(ProcessStatus.VERIFIED, uuid4(), voided_quote_ids=(quote_id,))
    )

    assert bot.sent[-1] == texts.PAYMENT_LINK_VOIDED
    session = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert session is not None and session.payment_started is False
    assert session.history[-1].content == texts.PAYMENT_LINK_VOIDED


async def test_without_a_conversation_nothing_happens() -> None:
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
    await _notifier(bot).notify_voided_links([quote_id])
    assert bot.sent == []


async def test_failures_are_logged_and_never_raised() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    bot.link_uow.fail = True
    with capture_logs() as logs:
        await _notifier(bot).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))
    assert logs[0]["event"] == "payment_notice_failed"


async def test_it_takes_the_conversation_lock_and_still_acts_if_busy() -> None:
    bot = BotHarness(payments=True)
    quote_id = await _menu_quote(bot)
    lock = FakeLock()
    await _notifier(bot, lock=lock).notify_outcome(_outcome(ProcessStatus.VERIFIED, quote_id))
    assert lock.events == ["acquire", "release"]

    busy = FakeLock(available=False)
    session = await _menu_session(bot)
    session.step = BotStep.AWAITING_PAYMENT
    await bot.sessions.save(CONVERSATION_ID, session.to_dict())
    with capture_logs() as logs:
        await _notifier(bot, lock=busy).notify_voided_links([quote_id])
    assert busy.events == ["denied"]
    assert any(e["event"] == "payment_notice_conversation_busy" for e in logs)
    assert bot.sent[-1].startswith(texts.PAYMENT_LINK_VOIDED_OPTIONS)
