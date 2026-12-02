"""Consulta periódica y vencimiento con margen sobre PostgreSQL y Redis reales (spec 10, fase 6)."""

from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from app.application.dtos.payment_link_dto import PaymentCheckStatus
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.application.use_cases.payment.check_mercado_pago_payment import CheckMercadoPagoPayment
from app.application.use_cases.payment.poll_mercado_pago_payments import (
    PollMercadoPagoPayments,
    PollSummary,
)
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.system_clock_adapter import (
    SystemClockAdapter,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_conversation_link_repository import (  # noqa: E501
    SqlAlchemyConversationLinkRepository,
)
from app.infrastructure.di import containers

from .test_manual_booking_flow import scenario as scenario_fixture
from .test_mercado_pago_processing import _approved, _quote, _scalar, _use_case

scenario = scenario_fixture
pytestmark = pytest.mark.integration

GRACE = timedelta(minutes=5)


def _gateway() -> FakePaymentGatewayAdapter:
    gateway = FakePaymentGatewayAdapter()
    gateway._ids = count(uuid4().int % 10**12)  # type: ignore[attr-defined]
    return gateway


async def _set_expiry(
    scenario: Any, quote_id: UUID, *, quote_ago: timedelta, link_ago: timedelta
) -> None:
    now = datetime.now(UTC)
    async with scenario[1]() as session:
        await session.execute(
            text("UPDATE quotes SET expires_at=:e WHERE id=:q"),
            {"e": now - quote_ago, "q": quote_id},
        )
        await session.execute(
            text("UPDATE quote_payment_links SET expires_at=:e WHERE quote_id=:q"),
            {"e": now - link_ago, "q": quote_id},
        )
        await session.commit()


async def _expire(scenario: Any) -> int:
    async with scenario[1]() as session, session.begin():
        return await containers.get_expire_due_quotes_use_case(session).execute()


async def _link_conversation(scenario: Any, quote_id: UUID) -> int:
    conversation_id = 1_600_000_000 + uuid4().int % 100_000_000
    client_id = await _scalar(scenario, "SELECT client_id FROM quotes WHERE id=:q", q=quote_id)
    now = datetime.now(UTC)
    async with scenario[1]() as session, session.begin():
        links = SqlAlchemyConversationLinkRepository(session)
        link = await links.ensure(conversation_id, client_id, now)
        link.link_client(client_id, at=now)
        link.link_quote(quote_id, at=now)
        await links.save(link)
    return conversation_id


# --- Vencimiento con margen (4.8) ----------------------------------------------------------------


async def test_a_quote_with_an_active_link_is_not_expired_within_the_margin(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    await _set_expiry(
        scenario, quote_id, quote_ago=timedelta(minutes=2), link_ago=timedelta(minutes=2)
    )

    await _expire(scenario)

    assert (
        await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id)
        == "PAYMENT_STARTED"
    )


async def test_a_quote_with_an_active_link_expires_after_the_margin(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    await _set_expiry(
        scenario, quote_id, quote_ago=timedelta(minutes=6), link_ago=timedelta(minutes=6)
    )

    await _expire(scenario)

    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
        "EXPIRED"
    )


async def test_without_an_active_link_the_quote_expires_on_time(scenario: Any) -> None:
    with_voided = await _quote(scenario)
    without_link = await _quote(scenario, with_link=False)
    for quote_id in (with_voided, without_link):
        async with scenario[1]() as session:
            await session.execute(
                text("UPDATE quotes SET expires_at=:e WHERE id=:q"),
                {"e": datetime.now(UTC) - timedelta(minutes=1), "q": quote_id},
            )
            await session.execute(
                text(
                    "UPDATE quote_payment_links SET status='VOIDED', voided_at=now() "
                    "WHERE quote_id=:q"
                ),
                {"q": quote_id},
            )
            await session.commit()

    await _expire(scenario)

    for quote_id in (with_voided, without_link):
        assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
            "EXPIRED"
        )


async def test_the_review_guard_still_applies(scenario: Any) -> None:
    """C8: un pago en revisión impide vencer aunque haya pasado el margen."""

    quote_id = await _quote(scenario)
    gateway = _gateway()
    await _set_expiry(scenario, quote_id, quote_ago=timedelta(minutes=1), link_ago=timedelta(0))
    remote = gateway.add_payment(
        quote_id=quote_id,
        amount=await _scalar(scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=quote_id)
        + 1,
        date_approved=datetime.now(UTC) - timedelta(minutes=2),
    )
    await _use_case(gateway).execute(remote.mp_payment_id)  # monto distinto: revisión manual
    await _set_expiry(
        scenario, quote_id, quote_ago=timedelta(minutes=30), link_ago=timedelta(minutes=30)
    )

    await _expire(scenario)

    assert (
        await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id)
        == "PAYMENT_STARTED"
    )


# --- Consulta periódica ---------------------------------------------------------------------


def _poller(gateway: FakePaymentGatewayAdapter) -> PollMercadoPagoPayments:
    return PollMercadoPagoPayments(
        gateway,
        containers.get_mercado_pago_unit_of_work(),
        _use_case(gateway),
        SystemClockAdapter(),
        grace=GRACE,
        notifier=containers.get_payment_notifier(),
        batch_size=500,
    )


async def _messages_for(scenario: Any, body: str, conversation_phone: str) -> int:
    return await _scalar(
        scenario,
        "SELECT count(*) FROM outbox_messages WHERE recipient_phone=:p AND payload->>'body'=:b",
        p=conversation_phone,
        b=body,
    )


async def test_the_poller_processes_the_payment_and_answers_the_client_once(
    scenario: Any,
) -> None:
    quote_id = await _quote(scenario)
    conversation_id = await _link_conversation(scenario, quote_id)
    sessions = containers.get_conversation_session_port()
    await sessions.save(
        conversation_id,
        BotSession(step=BotStep.AWAITING_PAYMENT, quote_id=str(quote_id)).to_dict(),
    )
    phone = await _scalar(
        scenario,
        "SELECT c.phone FROM clients c JOIN quotes q ON q.client_id=c.id WHERE q.id=:q",
        q=quote_id,
    )
    gateway = _gateway()
    await _approved(scenario, gateway, quote_id)

    first = await _poller(gateway).execute()

    assert first.processed >= 1 and first.failed == 0
    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
        "CONVERTED"
    )
    assert await _messages_for(scenario, texts.PAYMENT_APPROVED, phone) == 1
    stored = await sessions.get(conversation_id)
    assert stored is not None and stored["step"] == BotStep.PAYMENT_APPROVED.value

    # El cliente escribe "ya pagué" después: el pago ya estaba registrado y no se repite.
    check = CheckMercadoPagoPayment(
        gateway,
        _use_case(gateway),
        containers.get_mercado_pago_unit_of_work(),
        SystemClockAdapter(),
    )
    assert (await check.execute(quote_id)).status is PaymentCheckStatus.ALREADY_APPROVED
    # Otro ciclo no vuelve a tomar la cotización convertida ni envía nada.
    await _poller(gateway).execute()
    assert await _messages_for(scenario, texts.PAYMENT_APPROVED, phone) == 1
    await sessions.clear(conversation_id)


async def test_an_empty_poll_sends_nothing(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    summary = await _poller(_gateway()).execute()
    assert summary.failed == 0
    assert (
        await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id)
        == "PAYMENT_STARTED"
    )


async def test_without_adapter_the_poller_does_nothing(scenario: Any) -> None:
    await _quote(scenario)
    poller = PollMercadoPagoPayments(
        None,
        containers.get_mercado_pago_unit_of_work(),
        _use_case(None),
        SystemClockAdapter(),
        grace=GRACE,
    )
    assert await poller.execute() == PollSummary()


async def test_the_voided_rival_is_told_its_slot_is_gone(scenario: Any) -> None:
    winner = await _quote(scenario)
    rival = await _quote(scenario)
    rival_conversation = await _link_conversation(scenario, rival)
    phone = await _scalar(
        scenario,
        "SELECT c.phone FROM clients c JOIN quotes q ON q.client_id=c.id WHERE q.id=:q",
        q=rival,
    )
    before = await _messages_for(scenario, texts.PAYMENT_LINK_VOIDED, phone)
    gateway = _gateway()
    await _approved(scenario, gateway, winner)

    await _poller(gateway).execute()

    assert (
        await _scalar(scenario, "SELECT status FROM quote_payment_links WHERE quote_id=:q", q=rival)
        == "VOIDED"
    )
    assert await _messages_for(scenario, texts.PAYMENT_LINK_VOIDED, phone) == before + 1
    await containers.get_conversation_session_port().clear(rival_conversation)


# --- Más links que una página (punto 2 de la revisión del PR #64) -------------------------------


class _SearchLog(FakePaymentGatewayAdapter):
    """Registra qué cotizaciones buscó el cron y sirve de reloj: un segundo por búsqueda."""

    def __init__(self) -> None:
        super().__init__()
        self.searched: list[str] = []

    async def search_payments(self, external_reference: str) -> Any:
        self.searched.append(external_reference)
        return await super().search_payments(external_reference)

    def ticks(self) -> float:
        return float(len(self.searched))


async def _many_links(scenario: Any, count: int) -> list[UUID]:
    """Cotizaciones en PAYMENT_STARTED con un link vigente cada una, insertadas directamente."""

    quote_id = await _quote(scenario)
    ids = [uuid4() for _ in range(count)]
    now = datetime.now(UTC)
    async with scenario[1]() as session, session.begin():
        for index, new_id in enumerate(ids):
            await session.execute(
                text(
                    "INSERT INTO quotes (id, client_id, event_date, event_time, location_address, "
                    "location_district, package_id, services_subtotal, total_amount, "
                    "advance_amount, pending_balance, sent_at, expires_at, status, source) "
                    "SELECT :id, client_id, event_date, event_time, location_address, "
                    "location_district, package_id, services_subtotal, total_amount, "
                    "advance_amount, pending_balance, sent_at, expires_at, 'PAYMENT_STARTED', "
                    "'WHATSAPP' FROM quotes WHERE id=:q"
                ),
                {"id": new_id, "q": quote_id},
            )
            await session.execute(
                text(
                    "INSERT INTO quote_payment_links (quote_id, preference_id, checkout_url, "
                    "expires_at) VALUES (:q, :p, 'https://mp.test/checkout', :e)"
                ),
                {"q": new_id, "p": f"pref-{new_id.hex}", "e": now + timedelta(minutes=60 + index)},
            )
    return [quote_id, *ids]


async def _pollable(scenario: Any) -> int:
    return await _scalar(
        scenario,
        "SELECT count(*) FROM quote_payment_links l JOIN quotes q ON q.id=l.quote_id "
        "WHERE l.status IN ('ACTIVE','VOIDED') AND l.expires_at > now() - interval '5 minutes' "
        "AND q.status IN ('PAYMENT_STARTED','EXPIRED')",
    )


async def test_one_cycle_polls_more_links_than_a_page(scenario: Any) -> None:
    quote_ids = await _many_links(scenario, 70)
    gateway = _SearchLog()
    poller = PollMercadoPagoPayments(
        gateway,
        containers.get_mercado_pago_unit_of_work(),
        _use_case(gateway),
        SystemClockAdapter(),
        grace=GRACE,
    )

    summary = await poller.execute()

    assert summary.pending is False and summary.checked >= len(quote_ids)
    assert {str(quote_id) for quote_id in quote_ids} <= set(gateway.searched)
    assert len(gateway.searched) == len(set(gateway.searched))
    assert await _scalar(
        scenario,
        "SELECT count(*) FROM quote_payment_links WHERE quote_id = ANY(:ids) "
        "AND last_polled_at IS NOT NULL",
        ids=quote_ids,
    ) == len(quote_ids)


async def test_without_time_the_next_cycle_continues_where_it_stopped(scenario: Any) -> None:
    quote_ids = await _many_links(scenario, 70)
    total = await _pollable(scenario)
    gateway = _SearchLog()
    per_cycle = total // 2 + 1
    poller = PollMercadoPagoPayments(
        gateway,
        containers.get_mercado_pago_unit_of_work(),
        _use_case(gateway),
        SystemClockAdapter(),
        grace=GRACE,
        time_budget=timedelta(seconds=per_cycle),
        monotonic=gateway.ticks,
    )

    first = await poller.execute()
    second = await poller.execute()

    assert first.pending is True and first.checked == per_cycle
    # El segundo ciclo empieza por los que el primero no alcanzó: entre los dos, todos.
    second_new = gateway.searched[per_cycle:total]
    assert set(second_new).isdisjoint(gateway.searched[:per_cycle])
    assert {str(quote_id) for quote_id in quote_ids} <= set(gateway.searched)
    assert second.checked >= total - per_cycle
