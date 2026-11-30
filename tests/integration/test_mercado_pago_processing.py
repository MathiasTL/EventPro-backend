"""Cobro con Mercado Pago sobre PostgreSQL y Redis reales (spec 10, fase 3).

La pasarela es el adaptador simulado o el real con ``httpx.MockTransport``: ninguna prueba llama
a Mercado Pago. Las cotizaciones se arman con el registro manual y luego pasan a WHATSAPP, sin
el pago Yape de ese registro y con un link de pago vigente.
"""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from structlog.testing import capture_logs

from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoTransaction
from app.application.use_cases.payment.create_payment_link import (
    CreatePaymentLink,
    NoLinkReason,
)
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.domain.entities.payment import (
    ManualReviewReason,
    Payment,
    PaymentConcept,
    PaymentMethod,
)
from app.domain.entities.payment_link import PaymentLink
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_adapter import (  # noqa: E501
    MercadoPagoPaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_client import (  # noqa: E501
    MercadoPagoClient,
    build_mercado_pago_http_client,
)
from app.infrastructure.adapters.secondary.external_services.system_clock_adapter import (
    SystemClockAdapter,
)
from app.infrastructure.adapters.secondary.persistence.database import get_sessionmaker
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_link_repository import (  # noqa: E501
    SqlAlchemyPaymentLinkRepository,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_repository import (  # noqa: E501
    SqlAlchemyPaymentRepository,
)
from app.infrastructure.adapters.secondary.persistence.sqlalchemy_mercado_pago_unit_of_work import (  # noqa: E501
    SqlAlchemyMercadoPagoUnitOfWork,
)
from app.infrastructure.di import containers

from .test_manual_booking_flow import register
from .test_manual_booking_flow import scenario as scenario_fixture

scenario = scenario_fixture
pytestmark = pytest.mark.integration


# --- Preparación -------------------------------------------------------------------------------


async def _quote(scenario: Any, *, with_link: bool = True, status: str | None = None) -> UUID:
    """Cotización de WhatsApp sin pagos, con link vigente; misma fecha y hora del escenario."""

    client, factory, payload, headers, _ = scenario
    quote_id = uuid4()
    registered = await register(
        client, {**payload, "quote_id": str(quote_id)}, headers["SUPERADMIN"]
    )
    assert registered.status_code == 201, registered.text
    async with factory() as session:
        await session.execute(text("DELETE FROM payments WHERE quote_id=:q"), {"q": quote_id})
        await session.execute(
            text("UPDATE quotes SET source='WHATSAPP', status=COALESCE(:s, status) WHERE id=:q"),
            {"q": quote_id, "s": status},
        )
        await session.commit()
    if with_link:
        async with factory() as session, session.begin():
            await SqlAlchemyPaymentLinkRepository(session).add(
                PaymentLink(
                    quote_id=quote_id,
                    preference_id=f"pref-{quote_id.hex}",
                    checkout_url="https://www.mercadopago.com.pe/checkout/v1/redirect?pref_id=x",
                    expires_at=datetime.now(UTC) + timedelta(hours=2),
                )
            )
    return quote_id


async def _advance(scenario: Any, quote_id: UUID) -> Decimal:
    return await _scalar(scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=quote_id)


async def _scalar(scenario: Any, sql: str, **params: Any) -> Any:
    async with scenario[1]() as session:
        return await session.scalar(text(sql), params)


def _use_case(gateway: Any, unit_of_work: Any = None) -> ProcessMercadoPagoPayment:
    uow = unit_of_work or containers.get_mercado_pago_unit_of_work()
    clock = SystemClockAdapter()
    return ProcessMercadoPagoPayment(
        gateway, uow, clock, VoidConflictingPaymentLinks(uow, gateway, clock)
    )


async def _approved(scenario: Any, gateway: FakePaymentGatewayAdapter, quote_id: UUID) -> str:
    remote = gateway.add_payment(
        quote_id=quote_id,
        amount=await _advance(scenario, quote_id),
        date_approved=datetime.now(UTC) - timedelta(minutes=1),
        # La base es compartida por el módulo: ids únicos para no chocar entre pruebas.
        mp_payment_id=str(uuid4().int % 10**15),
    )
    return remote.mp_payment_id


# --- Camino feliz ------------------------------------------------------------------------------


async def test_approved_payment_creates_event_converts_quote_and_issues_contract(scenario):
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    mp_payment_id = await _approved(scenario, gateway, quote_id)

    outcome = await _use_case(gateway).execute(mp_payment_id)

    assert outcome.status is ProcessStatus.VERIFIED and outcome.contract_issued
    async with scenario[1]() as session:
        payment = (
            await session.execute(
                text(
                    "SELECT validation_status, payment_method, verified_by_user_id, event_id, "
                    "evidence_path, mp_date_approved FROM payments WHERE mp_payment_id=:m"
                ),
                {"m": mp_payment_id},
            )
        ).one()
    assert payment.validation_status == "VERIFIED" and payment.payment_method == "MERCADO_PAGO"
    assert payment.verified_by_user_id is None and payment.evidence_path is None
    assert payment.event_id == outcome.event_id and payment.mp_date_approved is not None
    assert (
        await _scalar(scenario, "SELECT status FROM events WHERE id=:e", e=outcome.event_id)
        == "AWAITING_SIGNATURE"
    )
    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
        "CONVERTED"
    )
    assert (
        await _scalar(
            scenario,
            "SELECT count(*) FROM contracts WHERE event_id=:e AND status='ISSUED'",
            e=outcome.event_id,
        )
        == 1
    )
    audit = await _scalar(
        scenario,
        "SELECT count(*) FROM audit_logs WHERE action='MP_PAYMENT_VERIFIED' "
        "AND user_id IS NULL AND entity_id=:p",
        p=outcome.payment_id,
    )
    assert audit == 1
    # El contrato lo emite el sistema: su auditoría tampoco tiene usuario.
    assert (
        await _scalar(
            scenario,
            "SELECT count(*) FROM audit_logs a JOIN contracts c ON c.id=a.entity_id "
            "WHERE a.action='CONTRACT_ISSUED' AND a.user_id IS NULL AND c.event_id=:e",
            e=outcome.event_id,
        )
        == 1
    )


# --- Concurrencia ------------------------------------------------------------------------------


async def test_the_same_payment_processed_twice_in_parallel_is_one_payment_event_and_contract(
    scenario,
):
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    mp_payment_id = await _approved(scenario, gateway, quote_id)
    use_case = _use_case(gateway)

    outcomes = await asyncio.gather(
        use_case.execute(mp_payment_id), use_case.execute(mp_payment_id)
    )

    assert sorted(o.status for o in outcomes) == [
        ProcessStatus.ALREADY_PROCESSED,
        ProcessStatus.VERIFIED,
    ]
    assert outcomes[0].payment_id == outcomes[1].payment_id
    payments = await _scalar(
        scenario, "SELECT count(*) FROM payments WHERE mp_payment_id=:m", m=mp_payment_id
    )
    events = await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=quote_id)
    contracts = await _scalar(
        scenario,
        "SELECT count(*) FROM contracts c JOIN events e ON e.id=c.event_id WHERE e.quote_id=:q",
        q=quote_id,
    )
    assert (payments, events, contracts) == (1, 1, 1)


async def test_two_link_payments_for_the_same_quote_in_parallel_leave_one_to_refund(scenario):
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    first = await _approved(scenario, gateway, quote_id)
    second = await _approved(scenario, gateway, quote_id)
    use_case = _use_case(gateway)

    outcomes = await asyncio.gather(use_case.execute(first), use_case.execute(second))

    assert sorted(o.status for o in outcomes) == [ProcessStatus.DUPLICATE, ProcessStatus.VERIFIED]
    statuses = await _scalar(
        scenario,
        "SELECT string_agg(validation_status, ',' ORDER BY validation_status) FROM payments "
        "WHERE quote_id=:q",
        q=quote_id,
    )
    assert statuses == "REFUND_PENDING,VERIFIED"
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=quote_id) == 1


# --- Fallos ------------------------------------------------------------------------------------


class _FailingIssuer:
    """Prepara el evento con el emisor real y falla al emitir el contrato."""

    def __init__(self, real: Any) -> None:
        self._real = real

    async def prepare_payment_event(self, event_id: UUID, quote_id: UUID) -> None:
        await self._real.prepare_payment_event(event_id, quote_id)

    async def issue_for_event(self, event_id: UUID, user_id: UUID | None = None) -> Any:
        raise RuntimeError("generador de PDF caído")


async def test_contract_failure_after_commit_keeps_the_payment_verified(scenario):
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    mp_payment_id = await _approved(scenario, gateway, quote_id)

    def build(session: AsyncSession) -> MercadoPagoTransaction:
        tx = containers.build_mercado_pago_transaction(session)
        return replace(tx, contracts=_FailingIssuer(tx.contracts))  # type: ignore[arg-type]

    uow = SqlAlchemyMercadoPagoUnitOfWork(get_sessionmaker(), build)
    with capture_logs() as logs:
        outcome = await _use_case(gateway, uow).execute(mp_payment_id)

    assert outcome.status is ProcessStatus.VERIFIED and not outcome.contract_issued
    assert (
        await _scalar(
            scenario,
            "SELECT validation_status FROM payments WHERE mp_payment_id=:m",
            m=mp_payment_id,
        )
        == "VERIFIED"
    )
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=quote_id) == 1
    assert (
        await _scalar(
            scenario, "SELECT count(*) FROM contracts WHERE event_id=:e", e=outcome.event_id
        )
        == 0
    )
    assert any(e["event"] == "mercado_pago_contract_failed" for e in logs)


def _gateway_answering_500() -> MercadoPagoPaymentGatewayAdapter:
    http = build_mercado_pago_http_client(
        timeout_seconds=1,
        connect_timeout_seconds=1,
        transport=httpx.MockTransport(lambda _: httpx.Response(500, text="Internal Server Error")),
    )
    return MercadoPagoPaymentGatewayAdapter(MercadoPagoClient(http, access_token="APP_USR-test"))


async def test_mercado_pago_answering_500_breaks_nothing(scenario):
    """DoD 4.3: con Mercado Pago en 500 nada se cae ni queda a medias."""

    quote_id = await _quote(scenario, with_link=False, status="SENT")
    gateway = _gateway_answering_500()
    uow = containers.get_mercado_pago_unit_of_work()

    outcome = await _use_case(gateway).execute("123456789")
    link = await CreatePaymentLink(gateway, uow, SystemClockAdapter()).execute(quote_id)

    assert outcome.status is ProcessStatus.GATEWAY_UNAVAILABLE and outcome.retryable
    assert link.link is None and link.reason is NoLinkReason.GATEWAY_UNAVAILABLE
    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == "SENT"
    assert (
        await _scalar(
            scenario, "SELECT count(*) FROM quote_payment_links WHERE quote_id=:q", q=quote_id
        )
        == 0
    )
    assert (
        await _scalar(scenario, "SELECT count(*) FROM payments WHERE quote_id=:q", q=quote_id) == 0
    )


# --- Link de pago ------------------------------------------------------------------------------


async def test_create_payment_link_stores_it_and_starts_the_payment(scenario):
    quote_id = await _quote(scenario, with_link=False, status="SENT")
    gateway = FakePaymentGatewayAdapter()
    use_case = CreatePaymentLink(
        gateway, containers.get_mercado_pago_unit_of_work(), SystemClockAdapter()
    )

    result = await use_case.execute(quote_id)
    again = await use_case.execute(quote_id)

    assert result.link is not None and again.link == result.link
    assert gateway.calls == ["create_preference"]
    assert (
        await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id)
        == "PAYMENT_STARTED"
    )
    stored = await _scalar(
        scenario, "SELECT preference_id FROM quote_payment_links WHERE quote_id=:q", q=quote_id
    )
    assert stored == result.link.preference_id


async def test_the_converted_event_voids_the_link_left_in_conflict(scenario):
    # El inventario del escenario tiene una sola unidad: dos shows a la misma hora chocan.
    quote_id = await _quote(scenario)
    rival_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    mp_payment_id = await _approved(scenario, gateway, quote_id)

    outcome = await _use_case(gateway).execute(mp_payment_id)

    assert outcome.voided_quote_ids == (rival_id,)
    status = await _scalar(
        scenario, "SELECT status FROM quote_payment_links WHERE quote_id=:q", q=rival_id
    )
    assert status == "VOIDED"
    assert (
        await _scalar(
            scenario, "SELECT status FROM quote_payment_links WHERE quote_id=:q", q=quote_id
        )
        == "ACTIVE"
    )
    # La preferencia del rival no existe en el doble: el vencimiento falla y no revierte nada.
    assert gateway.calls.count("expire_preference") == 1


# --- Regla C6 sobre HTTP -----------------------------------------------------------------------


async def test_conflict_payment_needs_a_resolution_note_to_be_approved(scenario):
    client, _, _, headers, _ = scenario
    winner = await _quote(scenario)
    loser = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    use_case = _use_case(gateway)
    assert (await use_case.execute(await _approved(scenario, gateway, winner))).status is (
        ProcessStatus.VERIFIED
    )
    # El cliente rival pagó a tiempo (link anulado en la carrera): queda en CONFLICT.
    late = await use_case.execute(await _approved(scenario, gateway, loser))
    assert late.status is ProcessStatus.MANUAL_REVIEW
    assert late.review_reason is ManualReviewReason.CONFLICT

    path = f"/api/v1/overrides/payments/{late.payment_id}/approve-simultaneous"
    rejected = await client.post(
        path, json={"action": "APPROVE", "notes": "Revisado"}, headers=headers["ENCARGADO"]
    )
    assert rejected.status_code == 409, rejected.text
    assert rejected.json()["type"].endswith("slot-still-in-conflict")
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=loser) == 0

    note = "Se contrató un segundo equipo de decoración para el cliente."
    approved = await client.post(
        path,
        json={"action": "APPROVE", "notes": "Revisado", "resolution_note": note},
        headers=headers["ENCARGADO"],
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["validation_status"] == "VERIFIED"
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=loser) == 1
    audit = await _scalar(
        scenario,
        "SELECT new_values FROM audit_logs WHERE action='APPROVE_OVERBOOKED_PAYMENT' "
        "AND entity_id=:p",
        p=late.payment_id,
    )
    assert audit["resolution_note"] == note
    assert audit["manual_review_reason"] == "CONFLICT"
    assert audit["availability_rechecked"] == "CONFLICT"


# --- Repositorios ------------------------------------------------------------------------------


async def test_insert_if_absent_and_lookups(scenario):
    quote_id = await _quote(scenario)
    factory = scenario[1]

    def payment() -> Payment:
        return Payment.from_mercado_pago(
            quote_id=quote_id,
            amount=Money(Decimal("10.00")),
            mp_payment_id="777000111",
            mp_date_approved=datetime.now(UTC),
        )

    first = payment()
    async with factory() as session, session.begin():
        repo = SqlAlchemyPaymentRepository(session, commit_on_save=False)
        assert await repo.insert_if_absent(first) is True
        assert await repo.insert_if_absent(payment()) is False
        found = await repo.get_by_mp_payment_id("777000111")
        assert found is not None and found.id == first.id
        assert await repo.find_verified_advance(quote_id) is None
    # Verificarlo exige un evento: se marca a mano para probar la búsqueda.
    async with factory() as session:
        await session.execute(
            text("UPDATE payments SET validation_status='VERIFIED' WHERE mp_payment_id='777000111'")
        )
        await session.commit()
    async with factory() as session:
        verified = await SqlAlchemyPaymentRepository(session).find_verified_advance(quote_id)
    assert verified is not None and verified.id == first.id
    assert verified.concept is PaymentConcept.ADVANCE
    assert verified.payment_method is PaymentMethod.MERCADO_PAGO


async def test_insert_if_absent_with_commit_on_save(scenario):
    quote_id = await _quote(scenario)
    async with scenario[1]() as session:
        repo = SqlAlchemyPaymentRepository(session)
        assert await repo.insert_if_absent(
            Payment.from_mercado_pago(
                quote_id=quote_id,
                amount=Money(Decimal("10.00")),
                mp_payment_id="777000222",
                mp_date_approved=datetime.now(UTC),
            )
        )
    assert (
        await _scalar(scenario, "SELECT count(*) FROM payments WHERE mp_payment_id='777000222'")
        == 1
    )


async def test_list_active_links_for_event_dates(scenario):
    first = await _quote(scenario)
    second = await _quote(scenario)
    day = await _scalar(scenario, "SELECT event_date FROM quotes WHERE id=:q", q=first)
    now = datetime.now(UTC)
    async with scenario[1]() as session:
        repo = SqlAlchemyPaymentLinkRepository(session)
        links = await repo.list_active_for_event_dates([day], now=now, exclude_quote_id=first)
        assert {link.quote_id for link in links} >= {second}
        assert first not in {link.quote_id for link in links}
        assert await repo.list_active_for_event_dates([], now=now) == ()
        later = await repo.list_active_for_event_dates([day], now=now + timedelta(hours=3))
        assert {link.quote_id for link in later}.isdisjoint({first, second})
