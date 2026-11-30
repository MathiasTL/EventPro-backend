"""Avisos al encargado y mensaje del pago en su transacción, sobre PostgreSQL y Redis (fase 7)."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.application.dtos.payment_link_dto import PaymentCheckStatus
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot import bot_payments as payments
from app.application.use_cases.payment.check_mercado_pago_payment import CheckMercadoPagoPayment
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.system_clock_adapter import (
    SystemClockAdapter,
)
from app.infrastructure.di import containers

from .test_manual_booking_flow import register
from .test_manual_booking_flow import scenario as scenario_fixture
from .test_mercado_pago_polling import _gateway, _link_conversation, _messages_for, _poller
from .test_mercado_pago_processing import _approved, _quote, _scalar

scenario = scenario_fixture
pytestmark = pytest.mark.integration


def _now() -> datetime:
    return datetime.now(UTC) - timedelta(minutes=1)


class _Killed(BaseException):
    """El trabajo se corta después del commit (timeout del worker o el proceso muere)."""


def _process(gateway: FakePaymentGatewayAdapter, *, attention: Any = None) -> Any:
    uow = containers.get_mercado_pago_unit_of_work()
    clock = SystemClockAdapter()
    return ProcessMercadoPagoPayment(
        gateway,
        uow,
        clock,
        VoidConflictingPaymentLinks(uow, gateway, clock),
        attention=attention,
    )


async def _phone(scenario: Any, quote_id: UUID) -> str:
    return await _scalar(
        scenario,
        "SELECT c.phone FROM clients c JOIN quotes q ON q.client_id=c.id WHERE q.id=:q",
        q=quote_id,
    )


# --- El mensaje al cliente queda con el pago ----------------------------------------------------


async def test_the_approval_message_survives_a_crash_after_the_commit(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    conversation_id = await _link_conversation(scenario, quote_id)
    phone = await _phone(scenario, quote_id)
    gateway = _gateway()
    mp_payment_id = await _approved(scenario, gateway, quote_id)
    process = _process(gateway)

    async def killed(event_id: UUID, quote_id: UUID) -> bool:
        raise _Killed

    process._issue_contract = killed
    with pytest.raises(_Killed):
        await process.execute(mp_payment_id)

    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
        "CONVERTED"
    )
    assert await _messages_for(scenario, texts.PAYMENT_APPROVED, phone) == 1

    # Reintento del webhook, otro ciclo del cron y "ya pagué": ninguno lo repite.
    retry = await _process(gateway).execute(mp_payment_id)
    assert retry.status is ProcessStatus.ALREADY_PROCESSED and not retry.client_notified
    await _poller(gateway).execute()
    check = CheckMercadoPagoPayment(
        gateway, _process(gateway), containers.get_mercado_pago_unit_of_work(), SystemClockAdapter()
    )
    result = await check.execute(quote_id)
    assert result.status is PaymentCheckStatus.ALREADY_APPROVED and result.repeated
    assert payments.check_reply(result) == texts.PAYMENT_APPROVED_FOLLOW_UP
    assert await _messages_for(scenario, texts.PAYMENT_APPROVED, phone) == 1

    # La sesión que no se llegó a actualizar se corrige con el estado guardado.
    async with containers.get_bot_unit_of_work()() as tx:
        state = await payments.stored_payment_state(tx, quote_id)
    assert state is payments.PaymentState.APPROVED
    assert conversation_id > 0


async def test_a_payment_in_review_queues_confirming_once(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    await _link_conversation(scenario, quote_id)
    phone = await _phone(scenario, quote_id)
    gateway = _gateway()
    amount = await _scalar(scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=quote_id)
    remote = gateway.add_payment(quote_id=quote_id, amount=amount + 1, date_approved=_now())

    first = await _process(gateway).execute(remote.mp_payment_id)
    again = await _process(gateway).execute(remote.mp_payment_id)

    assert first.status is ProcessStatus.MANUAL_REVIEW and first.client_notified
    assert again.status is ProcessStatus.ALREADY_PROCESSED
    assert await _messages_for(scenario, texts.PAYMENT_CONFIRMING, phone) == 1
    async with containers.get_bot_unit_of_work()() as tx:
        assert await payments.stored_payment_state(tx, quote_id) is payments.PaymentState.IN_REVIEW


async def test_the_manager_hears_about_it_through_the_sse_channel(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    conversation_id = await _link_conversation(scenario, quote_id)
    gateway = _gateway()
    amount = await _scalar(scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=quote_id)
    remote = gateway.add_payment(quote_id=quote_id, amount=amount + 1, date_approved=_now())
    subscription = await containers.get_conversation_event_subscriber().subscribe()
    try:
        outcome = await _process(
            gateway, attention=containers.get_payment_attention_notifier()
        ).execute(remote.mp_payment_id)
        event = await subscription.next_event(timeout=5)
        while event is not None and event.event.value != "payment.attention_required":
            event = await subscription.next_event(timeout=5)
    finally:
        await subscription.close()

    assert event is not None
    assert event.data == {
        "payment_id": str(outcome.payment_id),
        "quote_id": str(quote_id),
        "reason": "MISMATCH",
        "conversation_id": conversation_id,
    }


# --- GET /payments?attention=true -----------------------------------------------------------


async def _attention(scenario: Any, quote_id: UUID, role: str = "ENCARGADO") -> Any:
    client, _, _, headers, _ = scenario
    return await client.get(
        "/api/v1/payments",
        params={"attention": "true", "quote_id": str(quote_id)},
        headers=headers[role],
    )


async def test_the_attention_filter_lists_what_needs_a_manager(scenario: Any) -> None:
    client, _, payload, headers, _ = scenario
    # Pago con monto distinto (REQUIRES_MANUAL_APPROVAL) y duplicado (REFUND_PENDING).
    review_quote = await _quote(scenario)
    duplicate_quote = await _quote(scenario)
    gateway = _gateway()
    amount = await _scalar(
        scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=review_quote
    )
    await _process(gateway).execute(
        gateway.add_payment(
            quote_id=review_quote, amount=amount + 1, date_approved=_now()
        ).mp_payment_id
    )
    await _process(gateway).execute(await _approved(scenario, gateway, duplicate_quote))
    await _process(gateway).execute(await _approved(scenario, gateway, duplicate_quote))
    # Comprobante de Yape por validar (PENDING_VERIFICATION), de otro cliente.
    pending_quote = uuid4()
    registered = await register(
        client,
        {
            **payload,
            "quote_id": str(pending_quote),
            "phone": f"9{uuid4().int % 10**8:08d}",
            # Otra fecha: con cupo, el comprobante queda por validar y no en sobrecupo.
            "event_date": str(date.today() + timedelta(days=2000 + uuid4().int % 1000)),
        },
        headers["SUPERADMIN"],
    )
    assert registered.status_code == 201, registered.text

    pending = await _attention(scenario, pending_quote)
    review = await _attention(scenario, review_quote)
    duplicate = await _attention(scenario, duplicate_quote)
    everything = await client.get(
        "/api/v1/payments", params={"quote_id": str(duplicate_quote)}, headers=headers["ENCARGADO"]
    )

    assert pending.status_code == 200, pending.text
    assert [i["validation_status"] for i in pending.json()["items"]] == ["PENDING_VERIFICATION"]
    (in_review,) = review.json()["items"]
    assert in_review["validation_status"] == "REQUIRES_MANUAL_APPROVAL"
    assert in_review["manual_review_reason"] == "MISMATCH"
    # El adelanto verificado no necesita a nadie; el duplicado por devolver, sí.
    (refund,) = duplicate.json()["items"]
    assert refund["validation_status"] == "REFUND_PENDING"
    assert refund["manual_review_reason"] == "DUPLICATE"
    assert duplicate.json()["total"] == 1
    assert sorted(i["validation_status"] for i in everything.json()["items"]) == [
        "REFUND_PENDING",
        "VERIFIED",
    ]


@pytest.mark.parametrize(("role", "status"), [("SUPERADMIN", 200), ("OPERADOR", 403)])
async def test_the_attention_filter_is_for_managers_only(
    scenario: Any, role: str, status: int
) -> None:
    quote_id = await _quote(scenario)
    response = await _attention(scenario, quote_id, role)
    assert response.status_code == status, response.text


async def test_the_attention_filter_requires_authentication(scenario: Any) -> None:
    client = scenario[0]
    response = await client.get("/api/v1/payments", params={"attention": "true"})
    assert response.status_code == 401
