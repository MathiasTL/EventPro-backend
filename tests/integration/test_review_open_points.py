"""Puntos 4 y 5 de la revisión del PR #64 sobre PostgreSQL y Redis reales (sin corregir todavía).

Ver ``tests/application/test_review_open_points.py`` para el resto. ``xfail(strict=True)``:
confirman un problema real; al corregirlo pasarán y habrá que quitar la marca.
"""

from typing import Any

import pytest

from app.application.use_cases.payment.process_mercado_pago_payment import ProcessStatus
from app.domain.entities.payment import ManualReviewReason
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)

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
