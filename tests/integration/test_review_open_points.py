"""Puntos de la revisión del PR #64 sobre PostgreSQL y Redis reales.

Los puntos 4 y 5 siguen sin corregir: ``xfail(strict=True)`` confirma el problema y, al
corregirlo, obligará a quitar la marca. El punto 3 ya está corregido y se prueba con el cron
real. Ver ``tests/application/test_review_open_points.py`` para el resto.
"""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app.application.use_cases.payment.poll_mercado_pago_payments import PollMercadoPagoPayments
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.domain.entities.payment import ManualReviewReason
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.system_clock_adapter import (
    SystemClockAdapter,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_repository import (  # noqa: E501
    SqlAlchemyPaymentRepository,
)
from app.infrastructure.di import containers

from .test_manual_booking_flow import scenario as scenario_fixture
from .test_mercado_pago_processing import _approved, _quote, _scalar, _use_case
from .test_single_verified_advance import _yape_quote

scenario = scenario_fixture
pytestmark = pytest.mark.integration


# --- 4. Pagos de cotizaciones vencidas o canceladas en el panel -------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 4: el pago queda en REQUIRES_MANUAL_APPROVAL y en ?attention=true, pero "
    "aprobarlo siempre responde 409: EnsureQuoteEvent exige PAYMENT_STARTED y D4 impide reabrir la "
    "cotización. Solo se puede rechazar (devolver).",
)
@pytest.mark.parametrize(
    ("quote_status", "reason"),
    [("EXPIRED", ManualReviewReason.LATE_APPROVAL), ("CANCELLED", ManualReviewReason.MISMATCH)],
)
async def test_4_a_payment_listed_for_review_can_be_approved(
    scenario: Any, quote_status: str, reason: ManualReviewReason
) -> None:
    client, _, _, headers, _ = scenario
    quote_id = await _quote(scenario, status=quote_status)
    gateway = FakePaymentGatewayAdapter()
    outcome = await _use_case(gateway).execute(await _approved(scenario, gateway, quote_id))
    assert outcome.status is ProcessStatus.MANUAL_REVIEW
    assert outcome.review_reason is reason
    listed = await client.get(
        "/api/v1/payments",
        params={"attention": "true", "quote_id": str(quote_id)},
        headers=headers["ENCARGADO"],
    )
    assert [item["payment_id"] for item in listed.json()["items"]] == [str(outcome.payment_id)]

    approved = await client.post(
        f"/api/v1/overrides/payments/{outcome.payment_id}/approve-simultaneous",
        json={"action": "APPROVE", "notes": "Revisado", "resolution_note": "Acordado"},
        headers=headers["ENCARGADO"],
    )

    assert approved.status_code == 200, approved.text


# --- 5. Rechazo del comprobante -----------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 5: VerifyPayment(REJECTED) no encola ningún mensaje al cliente, aunque la API "
    "de develop lo promete y §4.3.6 de la spec lo exige.",
)
async def test_5_rejecting_a_receipt_tells_the_client(scenario: Any) -> None:
    client, _, _, headers, _ = scenario
    _, yape_id = await _yape_quote(scenario)
    before = await _scalar(scenario, "SELECT count(*) FROM outbox_messages")

    rejected = await client.patch(
        f"/api/v1/payments/{yape_id}/verify",
        json={"status": "REJECTED", "rejection_reason": "El monto no coincide"},
        headers=headers["ENCARGADO"],
    )

    assert rejected.status_code == 200, rejected.text
    assert await _scalar(scenario, "SELECT count(*) FROM outbox_messages") > before


# --- 3. Corte después del commit (corregido) ------------------------------------------------


async def test_3_the_cron_recovers_a_cut_after_commit_without_duplicating_the_contract(
    scenario: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    process = _use_case(gateway)
    original = ProcessMercadoPagoPayment._issue_contract
    calls = {"n": 0}

    async def cut_once(self: Any, event_id: Any, quote: Any) -> bool:
        calls["n"] += 1
        if calls["n"] == 1:
            raise asyncio.CancelledError  # el worker se corta tras confirmar el pago
        return await original(self, event_id, quote)

    monkeypatch.setattr(ProcessMercadoPagoPayment, "_issue_contract", cut_once)
    with pytest.raises(asyncio.CancelledError):
        await process.execute(await _approved(scenario, gateway, quote_id))
    event_id = await _scalar(scenario, "SELECT id FROM events WHERE quote_id=:q", q=quote_id)
    assert await _contracts(scenario, event_id) == 0

    poller = PollMercadoPagoPayments(
        gateway,
        containers.get_mercado_pago_unit_of_work(),
        process,
        SystemClockAdapter(),
        grace=timedelta(minutes=5),
    )
    first = await poller.execute()
    second = await poller.execute()

    assert first.recovered == 1 and second.recovered == 0
    assert await _contracts(scenario, event_id) == 1
    assert (
        await _scalar(
            scenario,
            "SELECT count(*) FROM outbox_messages WHERE payload->>'contract_id' IN "
            "(SELECT id::text FROM contracts WHERE event_id=:e)",
            e=event_id,
        )
        == 1
    )


async def test_3_lacks_contract_ignores_voided_contracts(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    outcome = await _use_case(gateway).execute(await _approved(scenario, gateway, quote_id))
    assert outcome.contract_issued is True
    factory = scenario[1]

    async def lacks() -> bool:
        async with factory() as session:
            return await SqlAlchemyPaymentRepository(session).lacks_contract(outcome.event_id)

    assert await lacks() is False
    async with factory() as session:
        await session.execute(
            text("UPDATE contracts SET status='VOIDED' WHERE event_id=:e"), {"e": outcome.event_id}
        )
        await session.commit()
    assert await lacks() is True


async def _contracts(scenario: Any, event_id: Any) -> int:
    return await _scalar(
        scenario,
        "SELECT count(*) FROM contracts WHERE event_id=:e AND status <> 'VOIDED'",
        e=event_id,
    )
