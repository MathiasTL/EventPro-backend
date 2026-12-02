"""Comprobante rechazado (§4.3.6, punto 5 de la revisión del PR #64).

El rechazo encola al cliente el motivo y, si el link sigue vigente, el link, en su misma
transacción; la sesión del bot vuelve a un paso donde se puede pagar o enviar otro comprobante.
"""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from app.application.dtos.payment_dto import VerifyPaymentInput
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.agent_session import AgentSession
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.application.use_cases.bot.payment_notifications import BotPaymentNotifier
from app.application.use_cases.payment.verify_payment import VerifyPaymentUseCase
from app.domain.entities.payment import Payment, PaymentConcept, PaymentMethod
from app.domain.entities.payment_link import PaymentLink
from app.domain.value_objects.money import Money
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    BotHarness,
    add_receipt_file,
    receipt_attachment,
)
from tests.application.test_conversation_agent import QUOTE_ARGS

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
REASON = "El monto no coincide"


class _Clock:
    def utcnow(self) -> datetime:
        return NOW


class _ClientMessages:
    def __init__(self, conversation_id: int | None = CONVERSATION_ID) -> None:
        self.sent: list[tuple[UUID, str]] = []
        self._conversation_id = conversation_id

    async def send(self, quote_id: UUID, text: str) -> int | None:
        if self._conversation_id is None:
            return None
        self.sent.append((quote_id, text))
        return self._conversation_id


def _yape() -> Payment:
    return Payment(
        quote_id=uuid4(),
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(Decimal("10.00")),
        evidence_path="uploads/advance.jpg",
    )


def _link(quote_id: UUID, **changes: object) -> PaymentLink:
    values: dict = {
        "quote_id": quote_id,
        "preference_id": "pref-1",
        "checkout_url": "https://mp.test/checkout?pref_id=pref-1",
        "expires_at": NOW + timedelta(hours=2),
    }
    values.update(changes)
    return PaymentLink(**values)


async def _reject(
    payment: Payment, link: PaymentLink | None, messages: _ClientMessages
) -> AsyncMock:
    payments = AsyncMock()
    payments.get_by_id.return_value = payment
    links = AsyncMock()
    links.get_by_quote_id.return_value = link
    notifier = AsyncMock()
    use_case = VerifyPaymentUseCase(
        payments, client_messages=messages, payment_links=links, notifier=notifier, clock=_Clock()
    )
    result = await use_case.execute(
        VerifyPaymentInput(
            payment_id=payment.id,
            action="REJECTED",
            verified_by_user_id=uuid4(),
            rejection_reason=REASON,
        )
    )
    assert result.validation_status.value == "REJECTED"
    payments.save.assert_awaited_once_with(payment)
    return notifier


# --- VerifyPayment ------------------------------------------------------------------------------


async def test_the_rejection_sends_the_reason_and_the_active_link() -> None:
    payment = _yape()
    messages = _ClientMessages()

    notifier = await _reject(payment, _link(payment.quote_id), messages)

    ((quote_id, body),) = messages.sent
    assert quote_id == payment.quote_id
    assert f"Motivo: {REASON}" in body
    assert "https://mp.test/checkout?pref_id=pref-1" in body
    assert "01/12/2026 12:00 (hora de Lima)" in body
    notifier.notify_receipt_rejected.assert_awaited_once_with(
        payment.quote_id, link_active=True, note=body
    )


@pytest.mark.parametrize(
    "link",
    [
        None,
        "expired",
        "voided",
    ],
)
async def test_without_an_active_link_only_the_reason_is_sent(link: str | None) -> None:
    payment = _yape()
    messages = _ClientMessages()
    stored = None
    if link == "expired":
        stored = _link(payment.quote_id, expires_at=NOW - timedelta(minutes=1))
    elif link == "voided":
        stored = _link(payment.quote_id)
        stored.void(NOW - timedelta(minutes=5))

    notifier = await _reject(payment, stored, messages)

    ((_, body),) = messages.sent
    assert body == texts.receipt_rejected(REASON)
    assert "mp.test" not in body
    notifier.notify_receipt_rejected.assert_awaited_once_with(
        payment.quote_id, link_active=False, note=body
    )


async def test_without_a_conversation_nothing_is_sent_and_the_session_is_untouched() -> None:
    payment = _yape()

    notifier = await _reject(payment, _link(payment.quote_id), _ClientMessages(None))

    notifier.notify_receipt_rejected.assert_not_awaited()


# --- Sesión del bot -----------------------------------------------------------------------------


async def _session(bot: BotHarness) -> dict:
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    return stored


def _notifier(bot: BotHarness) -> BotPaymentNotifier:
    return BotPaymentNotifier(unit_of_work=bot._unit_of_work, sessions=bot.sessions)


@pytest.mark.parametrize(
    ("link_active", "step"), [(True, BotStep.AWAITING_PAYMENT), (False, BotStep.PAID)]
)
async def test_the_menu_goes_back_to_waiting_for_the_payment(
    link_active: bool, step: BotStep
) -> None:
    bot = BotHarness(payments=True)
    await bot.run(*HAPPY_PATH)
    add_receipt_file(bot)
    await bot.say("", attachments=(receipt_attachment(),))
    stored = BotSession.from_dict(await _session(bot))
    assert stored is not None and stored.step is BotStep.PAYMENT_IN_REVIEW
    quote_id = UUID(str(stored.quote_id))
    note = texts.receipt_rejected(REASON)

    await _notifier(bot).notify_receipt_rejected(quote_id, link_active=link_active, note=note)

    reopened = BotSession.from_dict(await _session(bot))
    assert reopened is not None and reopened.step is step
    # Puede enviar otro comprobante, que se registra de nuevo.
    add_receipt_file(bot, attachment_id=2)
    assert await bot.say("", attachments=(receipt_attachment(2),)) == texts.RECEIPT_REGISTERED
    assert len(bot.register_receipt.registered) == 2


async def test_the_agent_is_no_longer_in_review_and_keeps_the_note() -> None:
    model = ScriptedLanguageModel([call("create_quote", **QUOTE_ARGS), say("Paga con el link.")])
    bot = BotHarness(model=model, payments=True)
    await bot.say("sí, confirmo")
    add_receipt_file(bot)
    await bot.say("", attachments=(receipt_attachment(),))
    before = AgentSession.from_dict(await _session(bot))
    assert before is not None and before.payment_state == "IN_REVIEW"
    note = texts.receipt_rejected(REASON)

    await _notifier(bot).notify_receipt_rejected(
        UUID(str(before.quote_id)), link_active=True, note=note
    )

    after = AgentSession.from_dict(await _session(bot))
    assert after is not None
    assert after.payment_state is None and after.payment_started is True
    assert after.history[-1].content == note
    add_receipt_file(bot, attachment_id=2)
    assert await bot.say("", attachments=(receipt_attachment(2),)) == texts.RECEIPT_REGISTERED


async def test_a_session_of_another_quote_or_without_session_is_untouched() -> None:
    bot = BotHarness(payments=True)
    await bot.run(*HAPPY_PATH)
    before = await _session(bot)

    await _notifier(bot).notify_receipt_rejected(uuid4(), link_active=True, note="x")

    assert await _session(bot) == before
    await bot.sessions.clear(CONVERSATION_ID)
    quote_id = UUID(str(before["quote_id"]))
    await _notifier(bot).notify_receipt_rejected(quote_id, link_active=True, note="x")
    assert await bot.sessions.get(CONVERSATION_ID) is None
