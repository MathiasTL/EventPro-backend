"""Lectura de "ya pagué" y del pedido de Yape, sesiones nuevas y el comprobante de una cotización
ya convertida (spec 10, fase 5)."""

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.application.use_cases.bot.agent_session import AgentSession
from app.application.use_cases.bot.bot_handoff import map_reason, receipt_summary
from app.application.use_cases.bot.bot_input import (
    asks_for_manual_payment,
    normalize,
    says_already_paid,
)
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.application.use_cases.payment.register_payment_receipt import (
    RegisterPaymentReceiptUseCase,
)
from app.domain.entities.conversation_link import HandoffReason
from app.domain.entities.quote import QuoteStatus
from app.domain.exceptions.quote_exceptions import (
    InvalidQuoteStateError,
    QuoteAlreadyConvertedError,
)
from tests.mercado_pago_support import make_quote


@pytest.mark.parametrize(
    "text",
    [
        "Ya pagué",
        "ya pague!",
        "Pagué con tarjeta",
        "listo, ya pagamos",
        "ya hice el pago",
        "Ya realicé la transferencia",
        "ya está el pago",
        "ya yapeé",
        "transferí hace un rato",
        "ya deposité",
    ],
)
def test_already_paid_variants(text: str) -> None:
    assert says_already_paid(normalize(text))
    assert not asks_for_manual_payment(normalize(text))


@pytest.mark.parametrize(
    "text",
    [
        "quiero pagar",
        "¿cómo pago?",
        "ya pago mañana",
        "pagar adelanto",
        "hola",
        "",
        # "Cancelé" también es anular la reserva: no cuenta como pago.
        "ya cancelé el adelanto",
    ],
)
def test_not_a_payment_notice(text: str) -> None:
    assert not says_already_paid(normalize(text))


@pytest.mark.parametrize(
    "text",
    ["Yape", "prefiero pagar por Yape", "por transferencia", "pásame la cuenta", "tienes Plin?"],
)
def test_manual_payment_requests(text: str) -> None:
    assert asks_for_manual_payment(normalize(text))


@pytest.mark.parametrize("text", ["quiero pagar", "gracias", "el link no abre"])
def test_not_a_manual_payment_request(text: str) -> None:
    assert not asks_for_manual_payment(normalize(text))


def test_menu_session_round_trips_the_payment_fields() -> None:
    session = BotSession(
        step=BotStep.AWAITING_PAYMENT,
        quote_id=str(uuid4()),
        quote_expires_at="2026-10-10T15:00:00+00:00",
        payment_link_url="https://mp.test/x",
        payment_link_expires_at="2026-10-10T15:00:00+00:00",
        payment_checks=1,
    )
    assert BotSession.from_dict(session.to_dict()) == session
    assert BotSession.from_dict({"step": "PAYMENT_APPROVED"}).step is BotStep.PAYMENT_APPROVED  # type: ignore[union-attr]


def test_agent_session_round_trips_and_old_sessions_still_load() -> None:
    session = AgentSession(
        quote_id="q", payment_started=True, manual_instructions_sent=True, payment_checks=1
    )
    assert AgentSession.from_dict(session.to_dict()) == session
    old = AgentSession.from_dict({"engine": "agent", "payment_started": True})
    assert old is not None and old.manual_instructions_sent is False and old.payment_checks == 0


def test_the_payment_handoff_uses_the_payment_reason() -> None:
    assert map_reason("payment_not_found") is HandoffReason.PAYMENT_RECEIPT


def test_receipt_summary_takes_a_note() -> None:
    assert receipt_summary("Cotización ab12", "Posible pago duplicado") == (
        "Cotización ab12. Posible pago duplicado"
    )
    assert receipt_summary(None, "Nota") == "Nota"
    assert receipt_summary(None) == "Comprobante de pago recibido"


async def test_a_receipt_for_a_converted_quote_raises_the_duplicate_error() -> None:
    quotes = AsyncMock()
    quotes.get_by_id.return_value = make_quote(status=QuoteStatus.CONVERTED)
    register = AsyncMock()
    use_case = RegisterPaymentReceiptUseCase(quotes, register)

    with pytest.raises(QuoteAlreadyConvertedError):
        await use_case.execute(uuid4(), "evidence/x.png")

    register.execute.assert_not_awaited()
    assert issubclass(QuoteAlreadyConvertedError, InvalidQuoteStateError)
