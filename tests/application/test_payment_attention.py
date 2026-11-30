"""Avisos al encargado (spec 10, 4.5) y mensaje al cliente en la transacción del pago (fase 7).

Los casos del bot (captura, "ya pagué" sin pago y link no creado o con vigencia corta) están en
``test_bot_payment_link.py`` y ``test_payment_receipt.py``; aquí van los del procesamiento del
pago y el servicio que publica el evento.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid4

import pytest

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.conversation_event_dto import ConversationEvent, ConversationEventType
from app.application.dtos.payment_attention_dto import (
    PaymentAttention,
    PaymentAttentionReason,
    attention_for_review,
)
from app.application.dtos.payment_link_dto import PaymentCheckStatus
from app.application.services.payment_attention_notifier import PaymentAttentionNotifier
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.payment.check_mercado_pago_payment import CheckMercadoPagoPayment
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.domain.entities.conversation_link import ConversationLink
from app.domain.entities.payment import ManualReviewReason
from app.domain.entities.quote import Quote, QuoteStatus
from app.infrastructure.adapters.secondary.events.in_memory_conversation_event_publisher import (
    InMemoryConversationEventPublisher,
)
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from tests.application.conversation_link_support import InMemoryConversationLinkRepository
from tests.mercado_pago_support import (
    ADVANCE,
    NOW,
    FixedClock,
    InMemoryMercadoPagoUnitOfWork,
    make_link,
    make_quote,
)

CONVERSATION = 4242


class _Killed(BaseException):
    """El trabajo se corta (como un timeout del worker): ni ``except Exception`` lo atrapa."""


class RecordingAttention:
    def __init__(self) -> None:
        self.notices: list[PaymentAttention] = []

    async def notify(self, attention: PaymentAttention) -> None:
        self.notices.append(attention)


class MemoryDedup:
    def __init__(self) -> None:
        self.keys: set[str] = set()

    async def claim(self, event_id: str, *, ttl_seconds: int) -> bool:
        if event_id in self.keys:
            return False
        self.keys.add(event_id)
        return True

    async def release(self, event_id: str) -> None:
        self.keys.discard(event_id)


def _setup(
    quote: Quote | None = None, *, conversation: bool = True
) -> tuple[
    ProcessMercadoPagoPayment,
    InMemoryMercadoPagoUnitOfWork,
    FakePaymentGatewayAdapter,
    Quote,
    RecordingAttention,
]:
    quote = quote or make_quote()
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=make_link(quote))
    if conversation:
        uow.state.conversations[quote.id] = CONVERSATION
    gateway = FakePaymentGatewayAdapter()
    attention = RecordingAttention()
    process = ProcessMercadoPagoPayment(gateway, uow, FixedClock(), attention=attention)
    return process, uow, gateway, quote, attention


def _pay(gateway: FakePaymentGatewayAdapter, quote: Quote, **changes: object) -> str:
    values: dict = {
        "quote_id": quote.id,
        "amount": ADVANCE,
        "date_approved": NOW - timedelta(minutes=1),
    }
    values.update(changes)
    return gateway.add_payment(**values).mp_payment_id


# --- Cada caso del procesamiento publica su motivo ------------------------------------------------


@pytest.mark.parametrize(
    ("availability", "reason"),
    [
        (AvailabilityStatus.REQUIRES_MANUAL_APPROVAL, PaymentAttentionReason.OVERBOOKED),
        (AvailabilityStatus.CONFLICT, PaymentAttentionReason.CONFLICT),
    ],
)
async def test_overbooking_and_conflict_tell_the_manager(
    availability: AvailabilityStatus, reason: PaymentAttentionReason
) -> None:
    process, uow, gateway, quote, attention = _setup()
    uow.state.availability[quote.id] = availability

    outcome = await process.execute(_pay(gateway, quote))

    (notice,) = attention.notices
    assert notice.reason is reason
    assert notice.payment_id == outcome.payment_id is not None
    assert notice.quote_id == quote.id and notice.conversation_id == CONVERSATION


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"amount": Decimal("9.99")}, PaymentAttentionReason.MISMATCH),
        ({"date_approved": None}, PaymentAttentionReason.MISMATCH),
        ({"date_approved": NOW + timedelta(hours=3)}, PaymentAttentionReason.LATE_APPROVAL),
    ],
)
async def test_discrepancies_tell_the_manager(
    changes: dict, reason: PaymentAttentionReason
) -> None:
    process, _, gateway, quote, attention = _setup()
    outcome = await process.execute(_pay(gateway, quote, **changes))
    assert [n.reason for n in attention.notices] == [reason]
    assert attention.notices[0].payment_id == outcome.payment_id


@pytest.mark.parametrize("changes", [{"currency": "USD"}, {"amount": Decimal("0")}])
async def test_an_unrecordable_payment_is_told_once_even_if_seen_again(changes: dict) -> None:
    """Moneda o monto imposibles: nada se registra y el cron lo verá cada minuto."""

    quote = make_quote()
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=make_link(quote))
    gateway = FakePaymentGatewayAdapter()
    publisher = InMemoryConversationEventPublisher()
    notifier = PaymentAttentionNotifier(publisher, dedup=MemoryDedup())
    process = ProcessMercadoPagoPayment(gateway, uow, FixedClock(), attention=notifier)
    mp_payment_id = _pay(gateway, quote, **changes)

    for _ in range(3):
        outcome = await process.execute(mp_payment_id)

    assert outcome.status is ProcessStatus.MANUAL_REVIEW and not outcome.client_notified
    (event,) = publisher.events
    assert event.data["reason"] == "MISMATCH" and event.data["payment_id"] is None
    assert uow.state.outbox == []


async def test_a_duplicate_to_refund_tells_the_manager() -> None:
    process, uow, gateway, quote, attention = _setup()
    await process.execute(_pay(gateway, quote))
    attention.notices.clear()

    outcome = await process.execute(_pay(gateway, quote))

    assert outcome.status is ProcessStatus.DUPLICATE
    (notice,) = attention.notices
    assert notice.reason is PaymentAttentionReason.DUPLICATE
    assert notice.payment_id == outcome.payment_id


async def test_a_contract_failure_after_approval_tells_the_manager() -> None:
    process, uow, gateway, quote, attention = _setup()
    uow.contracts.issue_for_event.side_effect = RuntimeError("pdf roto")

    outcome = await process.execute(_pay(gateway, quote))

    assert outcome.status is ProcessStatus.VERIFIED and not outcome.contract_issued
    (notice,) = attention.notices
    assert notice.reason is PaymentAttentionReason.CONTRACT_FAILED
    assert notice.payment_id == outcome.payment_id


async def test_an_approved_payment_with_its_contract_needs_no_one() -> None:
    process, _, gateway, quote, attention = _setup()
    mp_payment_id = _pay(gateway, quote)

    await process.execute(mp_payment_id)
    again = await process.execute(mp_payment_id)

    assert again.status is ProcessStatus.ALREADY_PROCESSED
    assert attention.notices == []


async def test_the_same_review_seen_twice_is_told_once() -> None:
    process, uow, gateway, quote, attention = _setup()
    uow.state.availability[quote.id] = AvailabilityStatus.CONFLICT
    mp_payment_id = _pay(gateway, quote)

    await process.execute(mp_payment_id)
    await process.execute(mp_payment_id)

    assert len(attention.notices) == 1


def test_every_review_reason_has_an_attention_reason() -> None:
    for reason in ManualReviewReason:
        assert attention_for_review(reason).value == reason.value
    assert attention_for_review(None) is PaymentAttentionReason.MISMATCH


# --- Mensaje al cliente en la transacción del pago ---------------------------------------------


@pytest.mark.parametrize(
    ("availability", "status", "text"),
    [
        (AvailabilityStatus.AVAILABLE, ProcessStatus.VERIFIED, texts.PAYMENT_APPROVED),
        (
            AvailabilityStatus.REQUIRES_MANUAL_APPROVAL,
            ProcessStatus.MANUAL_REVIEW,
            texts.PAYMENT_CONFIRMING,
        ),
    ],
)
async def test_the_client_message_is_queued_with_the_payment(
    availability: AvailabilityStatus, status: ProcessStatus, text: str
) -> None:
    process, uow, gateway, quote, _ = _setup()
    uow.state.availability[quote.id] = availability

    outcome = await process.execute(_pay(gateway, quote))

    assert outcome.status is status
    assert outcome.client_notified and outcome.conversation_id == CONVERSATION
    assert uow.state.outbox == [(quote.id, text)]


async def test_a_duplicate_queues_its_own_message() -> None:
    process, uow, gateway, quote, _ = _setup()
    await process.execute(_pay(gateway, quote))
    await process.execute(_pay(gateway, quote))
    assert [text for _, text in uow.state.outbox] == [
        texts.PAYMENT_APPROVED,
        texts.PAYMENT_DUPLICATE,
    ]


async def test_the_message_survives_a_failure_right_after_the_commit() -> None:
    """El trabajo muere al emitir el contrato: el pago y su mensaje ya estaban confirmados."""

    process, uow, gateway, quote, _ = _setup()
    uow.contracts.issue_for_event.side_effect = _Killed

    with pytest.raises(_Killed):
        await process.execute(_pay(gateway, quote))

    assert uow.state.outbox == [(quote.id, texts.PAYMENT_APPROVED)]
    assert uow.state.quotes[quote.id].status is QuoteStatus.CONVERTED


async def test_a_failed_registration_leaves_no_message() -> None:
    process, uow, gateway, quote, _ = _setup()
    uow.audit_port.record.side_effect = RuntimeError("base caida")

    with pytest.raises(RuntimeError):
        await process.execute(_pay(gateway, quote))

    assert uow.state.outbox == [] and uow.state.payments == {}


async def test_webhook_cron_and_already_paid_send_the_approval_once() -> None:
    process, uow, gateway, quote, _ = _setup()
    mp_payment_id = _pay(gateway, quote)
    check = CheckMercadoPagoPayment(gateway, process, uow, FixedClock())

    webhook = await process.execute(mp_payment_id)
    cron = await process.execute(mp_payment_id)
    already_paid = await check.execute(quote.id)

    assert webhook.client_notified
    assert cron.status is ProcessStatus.ALREADY_PROCESSED and not cron.client_notified
    assert already_paid.status is PaymentCheckStatus.ALREADY_APPROVED and already_paid.repeated
    assert uow.state.outbox == [(quote.id, texts.PAYMENT_APPROVED)]


async def test_already_paid_first_reports_that_the_message_was_queued() -> None:
    process, uow, gateway, quote, _ = _setup()
    _pay(gateway, quote)
    check = CheckMercadoPagoPayment(gateway, process, uow, FixedClock())

    result = await check.execute(quote.id)

    assert result.status is PaymentCheckStatus.APPROVED
    assert result.client_notified and not result.repeated
    assert uow.state.outbox == [(quote.id, texts.PAYMENT_APPROVED)]


async def test_a_quote_without_conversation_queues_nothing() -> None:
    process, uow, gateway, quote, _ = _setup(conversation=False)
    outcome = await process.execute(_pay(gateway, quote))
    assert outcome.status is ProcessStatus.VERIFIED and not outcome.client_notified
    assert uow.state.outbox == []


# --- PaymentAttentionNotifier --------------------------------------------------------------------


def _links_uow(repository: InMemoryConversationLinkRepository) -> Any:
    @asynccontextmanager
    async def open_links() -> AsyncIterator[InMemoryConversationLinkRepository]:
        yield repository

    return open_links


def _payload(event: ConversationEvent) -> dict[str, Any]:
    return event.to_envelope()


async def test_the_event_carries_payment_quote_reason_and_conversation() -> None:
    publisher = InMemoryConversationEventPublisher()
    payment_id, quote_id = uuid4(), uuid4()

    await PaymentAttentionNotifier(publisher).notify(
        PaymentAttention(PaymentAttentionReason.CONFLICT, quote_id, payment_id, conversation_id=7)
    )

    (event,) = publisher.events
    assert event.event is ConversationEventType.PAYMENT_ATTENTION_REQUIRED
    assert _payload(event) == {
        "v": 1,
        "event": "payment.attention_required",
        "data": {
            "payment_id": str(payment_id),
            "quote_id": str(quote_id),
            "reason": "CONFLICT",
            "conversation_id": 7,
        },
    }
    # El sobre se puede leer de vuelta (el suscriptor SSE descarta lo desconocido).
    assert ConversationEvent.from_envelope(_payload(event)) == event


async def test_the_conversation_is_found_by_the_quote() -> None:
    publisher = InMemoryConversationEventPublisher()
    repository = InMemoryConversationLinkRepository()
    quote_id = uuid4()
    link = ConversationLink.create(chatwoot_conversation_id=31, client_id=None, now=NOW)
    link.link_quote(quote_id, at=NOW)
    repository.put(link)

    await PaymentAttentionNotifier(publisher, links=_links_uow(repository)).notify(
        PaymentAttention(PaymentAttentionReason.DUPLICATE, quote_id)
    )

    assert publisher.events[0].data["conversation_id"] == 31


async def test_without_a_conversation_the_event_still_goes_out() -> None:
    publisher = InMemoryConversationEventPublisher()
    notifier = PaymentAttentionNotifier(
        publisher, links=_links_uow(InMemoryConversationLinkRepository())
    )
    await notifier.notify(PaymentAttention(PaymentAttentionReason.MISMATCH, uuid4()))
    assert publisher.events[0].data["conversation_id"] is None


async def test_a_publisher_failure_is_swallowed() -> None:
    notifier = PaymentAttentionNotifier(
        InMemoryConversationEventPublisher(error=RuntimeError("redis"))
    )
    await notifier.notify(PaymentAttention(PaymentAttentionReason.CONFLICT, uuid4()))


async def test_the_dedup_key_is_scoped_by_reason() -> None:
    publisher = InMemoryConversationEventPublisher()
    dedup = MemoryDedup()
    notifier = PaymentAttentionNotifier(publisher, dedup=dedup)
    quote_id = uuid4()

    for reason in (PaymentAttentionReason.MISMATCH, PaymentAttentionReason.MISMATCH):
        await notifier.notify(PaymentAttention(reason, quote_id, dedup_key="mp:1"))
    await notifier.notify(
        PaymentAttention(PaymentAttentionReason.LATE_APPROVAL, quote_id, dedup_key="mp:1")
    )
    # Sin clave no hay deduplicación (un "ya pagué" sin pago se avisa cada vez).
    await notifier.notify(PaymentAttention(PaymentAttentionReason.PAYMENT_NOT_FOUND, quote_id))
    await notifier.notify(PaymentAttention(PaymentAttentionReason.PAYMENT_NOT_FOUND, quote_id))

    assert [e.data["reason"] for e in publisher.events] == [
        "MISMATCH",
        "LATE_APPROVAL",
        "PAYMENT_NOT_FOUND",
        "PAYMENT_NOT_FOUND",
    ]


def test_the_attention_event_type_name() -> None:
    assert ConversationEventType.PAYMENT_ATTENTION_REQUIRED.value == "payment.attention_required"
