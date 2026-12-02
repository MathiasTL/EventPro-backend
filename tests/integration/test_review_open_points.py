"""Puntos de la revisión del PR #64 sobre PostgreSQL y Redis reales.

Puntos 3 (con el cron real), 4 y 5, ya corregidos. Ver
``tests/application/test_review_open_points.py`` para el resto.
"""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from structlog.testing import capture_logs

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
from .test_mercado_pago_polling import _link_conversation
from .test_mercado_pago_processing import _approved, _quote, _scalar, _use_case
from .test_single_verified_advance import _yape_quote

scenario = scenario_fixture
pytestmark = pytest.mark.integration


# --- 4. Pagos de cotizaciones vencidas o canceladas (corregido) --------------------------------


@pytest.mark.parametrize(
    ("quote_status", "reason"),
    [("EXPIRED", ManualReviewReason.LATE_APPROVAL), ("CANCELLED", ManualReviewReason.MISMATCH)],
)
async def test_4_a_payment_whose_quote_no_longer_admits_the_event_is_refunded(
    scenario: Any, quote_status: str, reason: ManualReviewReason
) -> None:
    client, _, _, headers, _ = scenario
    staff = headers["ENCARGADO"]
    quote_id = await _quote(scenario, status=quote_status)
    gateway = FakePaymentGatewayAdapter()
    outcome = await _use_case(gateway).execute(await _approved(scenario, gateway, quote_id))
    assert outcome.status is ProcessStatus.MANUAL_REVIEW
    assert outcome.review_reason is reason

    listed = await client.get(
        "/api/v1/payments",
        params={"attention": "true", "quote_id": str(quote_id)},
        headers=staff,
    )
    (item,) = listed.json()["items"]
    assert item["payment_id"] == str(outcome.payment_id)
    assert item["approvable"] is False
    assert item["approvable_reason"] == "QUOTE_NOT_CONVERTIBLE"
    detail = await client.get(f"/api/v1/payments/{outcome.payment_id}", headers=staff)
    assert detail.json()["approvable_reason"] == "QUOTE_NOT_CONVERTIBLE"

    path = f"/api/v1/overrides/payments/{outcome.payment_id}/approve-simultaneous"
    approved = await client.post(
        path,
        json={"action": "APPROVE", "notes": "Revisado", "resolution_note": "Acordado"},
        headers=staff,
    )
    assert approved.status_code == 409, approved.text
    assert approved.json()["type"].endswith("/quote-not-convertible")
    assert quote_status in approved.json()["detail"]
    assert "devolver el pago" in approved.json()["detail"]
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=quote_id) == 0

    # La devolución sigue funcionando: rechazar lo deja pendiente y luego se confirma.
    rejected = await client.post(
        path, json={"action": "REJECT", "notes": "Cotización cerrada"}, headers=staff
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["validation_status"] == "REFUND_PENDING"
    refunded = await client.patch(
        f"/api/v1/payments/{outcome.payment_id}/refund",
        json={"refund_method": "YAPE"},
        headers=staff,
    )
    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["validation_status"] == "REFUNDED"
    final = await client.get(f"/api/v1/payments/{outcome.payment_id}", headers=staff)
    assert final.json()["approvable_reason"] == "PAYMENT_NOT_PENDING"


async def test_4_verifying_a_receipt_of_a_cancelled_quote_is_quote_not_convertible(
    scenario: Any,
) -> None:
    client, _, _, headers, _ = scenario
    quote_id, yape_id = await _yape_quote(scenario)
    async with scenario[1]() as session:
        await session.execute(
            text("UPDATE quotes SET status='CANCELLED' WHERE id=:q"), {"q": quote_id}
        )
        await session.commit()

    detail = await client.get(f"/api/v1/payments/{yape_id}", headers=headers["ENCARGADO"])
    verified = await client.patch(
        f"/api/v1/payments/{yape_id}/verify",
        json={"status": "VERIFIED"},
        headers=headers["ENCARGADO"],
    )

    assert detail.json()["approvable"] is False
    assert verified.status_code == 409, verified.text
    assert verified.json()["type"].endswith("/quote-not-convertible")


async def test_4_a_payment_of_a_quote_awaiting_payment_is_approvable(scenario: Any) -> None:
    client, _, _, headers, _ = scenario
    _, yape_id = await _yape_quote(scenario)

    detail = await client.get(f"/api/v1/payments/{yape_id}", headers=headers["ENCARGADO"])

    assert detail.json()["approvable"] is True
    assert detail.json()["approvable_reason"] is None


# --- 5. Rechazo del comprobante (corregido) ------------------------------------------------------


async def _reject(scenario: Any, payment_id: str) -> Any:
    client, _, _, headers, _ = scenario
    return await client.patch(
        f"/api/v1/payments/{payment_id}/verify",
        json={"status": "REJECTED", "rejection_reason": "El monto no coincide"},
        headers=headers["ENCARGADO"],
    )


async def _rejection_messages(scenario: Any) -> list[str]:
    async with scenario[1]() as session:
        rows = await session.scalars(
            text(
                "SELECT payload->>'body' FROM outbox_messages "
                "WHERE payload->>'body' LIKE '%No pudimos validar tu comprobante%'"
            )
        )
        return list(rows)


async def test_5_rejecting_a_receipt_tells_the_client_with_the_active_link(scenario: Any) -> None:
    quote_id, yape_id = await _yape_quote(scenario)
    await _link_conversation(scenario, quote_id)
    before = await _rejection_messages(scenario)

    rejected = await _reject(scenario, yape_id)

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["validation_status"] == "REJECTED"
    (body,) = [message for message in await _rejection_messages(scenario) if message not in before]
    assert "Motivo: El monto no coincide" in body
    link = await _scalar(
        scenario, "SELECT checkout_url FROM quote_payment_links WHERE quote_id=:q", q=quote_id
    )
    assert link in body


async def test_5_without_an_active_link_the_message_asks_for_another_receipt(
    scenario: Any,
) -> None:
    quote_id, yape_id = await _yape_quote(scenario)
    await _link_conversation(scenario, quote_id)
    async with scenario[1]() as session:
        await session.execute(
            text(
                "UPDATE quote_payment_links SET status='VOIDED', voided_at=now() WHERE quote_id=:q"
            ),
            {"q": quote_id},
        )
        await session.commit()
    before = await _rejection_messages(scenario)

    assert (await _reject(scenario, yape_id)).status_code == 200

    (body,) = [message for message in await _rejection_messages(scenario) if message not in before]
    assert "envía aquí otro comprobante" in body
    assert "mercadopago" not in body


async def test_5_without_a_conversation_the_rejection_is_only_logged(scenario: Any) -> None:
    _, yape_id = await _yape_quote(scenario)
    before = await _rejection_messages(scenario)

    with capture_logs() as logs:
        rejected = await _reject(scenario, yape_id)

    assert rejected.status_code == 200, rejected.text
    assert await _rejection_messages(scenario) == before
    assert any(
        entry["event"] == "payment_rejection_not_notified"
        and entry.get("reason") == "no_conversation"
        for entry in logs
    )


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
