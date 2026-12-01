"""Un solo adelanto VERIFIED por cotización (revisión del PR #64).

Un comprobante de Yape y un pago con el link de Mercado Pago pueden llegar para la misma
cotización. El primero que se verifica gana; el otro ya no puede verificarse (409) y el encargado
lo devuelve como duplicado o lo rechaza con motivo. PostgreSQL lo garantiza con el índice único
parcial ``uq_payments_verified_advance``.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from app.application.dtos.payment_dto import VerifyPaymentInput
from app.application.use_cases.contract.ensure_quote_event import EnsureQuoteEvent
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.verify_payment import VerifyPaymentUseCase
from app.domain.entities.payment_link import PaymentLink
from app.domain.exceptions.payment_exceptions import AdvanceAlreadyVerifiedError
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.system_clock_adapter import (
    SystemClockAdapter,
)
from app.infrastructure.adapters.secondary.persistence.quote_event_store import (
    SqlAlchemyQuoteEventStore,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_link_repository import (  # noqa: E501
    SqlAlchemyPaymentLinkRepository,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_repository import (  # noqa: E501
    SqlAlchemyPaymentRepository,
)
from app.infrastructure.di import containers

from .test_manual_booking_flow import PNG, confirm, register
from .test_manual_booking_flow import scenario as scenario_fixture

scenario = scenario_fixture
pytestmark = pytest.mark.integration


# --- Preparación -------------------------------------------------------------------------------


async def _yape_quote(scenario: Any) -> tuple[UUID, str]:
    """Cotización de WhatsApp con link vigente y un comprobante de Yape pendiente."""

    client, factory, payload, headers, _ = scenario
    registered = await register(client, payload, headers["SUPERADMIN"])
    assert registered.status_code == 201, registered.text
    quote_id = UUID(payload["quote_id"])
    async with factory() as session:
        await session.execute(
            text("UPDATE quotes SET source='WHATSAPP' WHERE id=:q"), {"q": quote_id}
        )
        await session.commit()
    async with factory() as session, session.begin():
        await SqlAlchemyPaymentLinkRepository(session).add(
            PaymentLink(
                quote_id=quote_id,
                preference_id=f"pref-{quote_id.hex}",
                checkout_url="https://www.mercadopago.com.pe/checkout/v1/redirect?pref_id=x",
                expires_at=datetime.now(UTC) + timedelta(hours=2),
            )
        )
    return quote_id, registered.json()["payment_id"]


async def _pay_with_link(scenario: Any, quote_id: UUID) -> Any:
    gateway = FakePaymentGatewayAdapter()
    advance = await _scalar(scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=quote_id)
    remote = gateway.add_payment(
        quote_id=quote_id,
        amount=advance,
        date_approved=datetime.now(UTC) - timedelta(minutes=1),
        mp_payment_id=str(uuid4().int % 10**15),
    )
    use_case = ProcessMercadoPagoPayment(
        gateway, containers.get_mercado_pago_unit_of_work(), SystemClockAdapter()
    )
    return await use_case.execute(remote.mp_payment_id)


async def _scalar(scenario: Any, sql: str, **params: Any) -> Any:
    async with scenario[1]() as session:
        return await session.scalar(text(sql), params)


async def _verified_count(scenario: Any, quote_id: UUID) -> int:
    return await _scalar(
        scenario,
        "SELECT count(*) FROM payments WHERE quote_id=:q AND concept='ADVANCE' "
        "AND validation_status='VERIFIED'",
        q=quote_id,
    )


async def _verify(scenario: Any, payment_id: str, **body: Any) -> Any:
    client, _, _, headers, _ = scenario
    return await client.patch(
        f"/api/v1/payments/{payment_id}/verify",
        json={"status": "VERIFIED", **body},
        headers=headers["ENCARGADO"],
    )


async def _staff_yape(scenario: Any, quote_id: UUID) -> str:
    """Comprobante de Yape registrado por el encargado (POST /payments/advance)."""

    client, _, _, headers, _ = scenario
    advance = await _scalar(scenario, "SELECT advance_amount FROM quotes WHERE id=:q", q=quote_id)
    response = await client.post(
        "/api/v1/payments/advance",
        data={"quote_id": str(quote_id), "payment_method": "YAPE", "amount": str(advance)},
        files={"receipt_file": ("receipt.png", PNG, "image/png")},
        headers=headers["ENCARGADO"],
    )
    assert response.status_code == 201, response.text
    return response.json()["payment_id"]


# --- Caso de Mathias ---------------------------------------------------------------------------


async def test_yape_pending_then_link_approved_blocks_verifying_the_yape(scenario):
    quote_id, yape_id = await _yape_quote(scenario)
    outcome = await _pay_with_link(scenario, quote_id)
    assert outcome.status is ProcessStatus.VERIFIED

    result = await _verify(scenario, yape_id)

    assert result.status_code == 409, result.text
    assert result.json()["type"].endswith("/advance-already-verified")
    assert await _verified_count(scenario, quote_id) == 1
    assert (
        await _scalar(scenario, "SELECT validation_status FROM payments WHERE id=:p", p=yape_id)
        == "PENDING_VERIFICATION"
    )


async def test_yape_verified_then_link_approved_is_a_duplicate(scenario):
    quote_id, yape_id = await _yape_quote(scenario)
    assert (await _verify(scenario, yape_id)).status_code == 200

    outcome = await _pay_with_link(scenario, quote_id)

    assert outcome.status is ProcessStatus.DUPLICATE
    assert await _verified_count(scenario, quote_id) == 1


async def test_link_approved_then_staff_yape_cannot_be_verified(scenario):
    quote_id, first_yape = await _yape_quote(scenario)
    # Sin el Yape del registro: solo el link paga la cotización.
    async with scenario[1]() as session:
        await session.execute(text("DELETE FROM payments WHERE id=:p"), {"p": first_yape})
        await session.commit()
    assert (await _pay_with_link(scenario, quote_id)).status is ProcessStatus.VERIFIED
    yape_id = await _staff_yape(scenario, quote_id)

    with_event = await _verify(scenario, yape_id)
    assert with_event.status_code == 409, with_event.text
    assert with_event.json()["type"].endswith("/advance-already-verified")
    assert await _verified_count(scenario, quote_id) == 1


# --- El adelanto que sobra no queda trabado ----------------------------------------------------


async def test_leftover_yape_goes_to_refund_pending_as_duplicate_and_then_refunded(scenario):
    client, _, _, headers, _ = scenario
    quote_id, yape_id = await _yape_quote(scenario)
    await _pay_with_link(scenario, quote_id)

    duplicate = await client.patch(
        f"/api/v1/payments/{yape_id}/verify",
        json={"status": "DUPLICATE"},
        headers=headers["ENCARGADO"],
    )
    assert duplicate.status_code == 200, duplicate.text
    assert duplicate.json()["validation_status"] == "REFUND_PENDING"
    assert (
        await _scalar(scenario, "SELECT manual_review_reason FROM payments WHERE id=:p", p=yape_id)
        == "DUPLICATE"
    )

    refunded = await client.patch(
        f"/api/v1/payments/{yape_id}/refund",
        json={"refund_method": "YAPE"},
        headers=headers["ENCARGADO"],
    )
    assert refunded.status_code == 200, refunded.text
    assert refunded.json()["validation_status"] == "REFUNDED"
    assert await _verified_count(scenario, quote_id) == 1


async def test_leftover_yape_can_be_rejected_with_reason(scenario):
    client, _, _, headers, _ = scenario
    quote_id, yape_id = await _yape_quote(scenario)
    await _pay_with_link(scenario, quote_id)

    rejected = await client.patch(
        f"/api/v1/payments/{yape_id}/verify",
        json={"status": "REJECTED", "rejection_reason": "Pagó con el link"},
        headers=headers["ENCARGADO"],
    )

    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["validation_status"] == "REJECTED"


async def test_duplicate_requires_a_verified_advance(scenario):
    client, _, _, headers, _ = scenario
    _, yape_id = await _yape_quote(scenario)

    result = await client.patch(
        f"/api/v1/payments/{yape_id}/verify",
        json={"status": "DUPLICATE"},
        headers=headers["ENCARGADO"],
    )

    assert result.status_code == 409, result.text
    assert (
        await _scalar(scenario, "SELECT validation_status FROM payments WHERE id=:p", p=yape_id)
        == "PENDING_VERIFICATION"
    )


# --- Restricción en PostgreSQL -----------------------------------------------------------------


async def test_database_rejects_a_second_verified_advance(scenario):
    quote_id, yape_id = await _yape_quote(scenario)
    assert (await _verify(scenario, yape_id)).status_code == 200
    second = await _staff_yape(scenario, quote_id)

    with pytest.raises(IntegrityError, match="uq_payments_verified_advance"):
        async with scenario[1]() as session:
            await session.execute(
                text(
                    "UPDATE payments SET validation_status='VERIFIED', "
                    "verified_by_user_id=:u, verified_at=now() WHERE id=:p"
                ),
                {"p": second, "u": str(scenario[4]["ENCARGADO"])},
            )
            await session.commit()
    assert await _verified_count(scenario, quote_id) == 1


async def test_repository_translates_the_unique_violation(scenario):
    quote_id, yape_id = await _yape_quote(scenario)
    assert (await _verify(scenario, yape_id)).status_code == 200
    second = UUID(await _staff_yape(scenario, quote_id))

    async with scenario[1]() as session:
        payments = SqlAlchemyPaymentRepository(session, commit_on_save=False)
        payment = await payments.get_by_id(second)
        assert payment is not None
        payment.verify(
            verified_by_user_id=scenario[4]["ENCARGADO"],
            event_id=None,
            verified_at=datetime.now(UTC),
        )
        with pytest.raises(AdvanceAlreadyVerifiedError):
            await payments.save(payment)


async def test_concurrent_verifications_of_the_same_quote_only_one_wins(scenario):
    quote_id, first = await _yape_quote(scenario)
    second = await _staff_yape_while_pending(scenario, quote_id)
    staff = scenario[4]["ENCARGADO"]
    factory = scenario[1]

    async def verify(payment_id: str) -> str:
        async with factory() as session:
            use_case = VerifyPaymentUseCase(
                SqlAlchemyPaymentRepository(session, commit_on_save=False),
                containers.get_contract_use_case(session),
                _ensure_event(session),
            )
            try:
                await use_case.execute(
                    VerifyPaymentInput(
                        payment_id=UUID(payment_id),
                        action="VERIFIED",
                        verified_by_user_id=staff,
                    )
                )
                await session.commit()
            except AdvanceAlreadyVerifiedError:
                await session.rollback()
                return "lost"
            return "won"

    results = await asyncio.gather(verify(first), verify(second))

    assert sorted(results) == ["lost", "won"]
    assert await _verified_count(scenario, quote_id) == 1
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=quote_id) == 1


async def test_concurrent_verifications_with_explicit_event_only_one_wins(scenario):
    """Con ``event_id`` explícito no se toma el candado de la cotización: decide el índice."""

    quote_id, first = await _yape_quote(scenario)
    second = await _staff_yape_while_pending(scenario, quote_id)
    staff = scenario[4]["ENCARGADO"]
    factory = scenario[1]
    async with factory() as session:
        created = await _ensure_event(session).ensure_event(quote_id, check_availability=False)
        await session.commit()
    event_id = created.event_id

    async def verify(payment_id: str) -> str:
        async with factory() as session:
            use_case = VerifyPaymentUseCase(
                SqlAlchemyPaymentRepository(session, commit_on_save=False)
            )
            try:
                await use_case.execute(
                    VerifyPaymentInput(
                        payment_id=UUID(payment_id),
                        action="VERIFIED",
                        verified_by_user_id=staff,
                        event_id=event_id,
                    )
                )
                await session.commit()
            except AdvanceAlreadyVerifiedError:
                await session.rollback()
                return "lost"
            return "won"

    results = await asyncio.gather(verify(first), verify(second))

    assert sorted(results) == ["lost", "won"]
    assert await _verified_count(scenario, quote_id) == 1


def _ensure_event(session: Any) -> EnsureQuoteEvent:
    return EnsureQuoteEvent(
        SqlAlchemyQuoteEventStore(session),
        containers.get_catalog_read_port(session),
        containers.get_availability_port(session),
    )


async def _staff_yape_while_pending(scenario: Any, quote_id: UUID) -> str:
    """Segundo comprobante pendiente: la guarda de adelanto activo no lo permite por API."""

    async with scenario[1]() as session:
        payment_id = await session.scalar(
            text(
                "INSERT INTO payments (quote_id, concept, payment_method, amount, evidence_path) "
                "SELECT quote_id, concept, 'PLIN', amount, evidence_path FROM payments "
                "WHERE quote_id=:q LIMIT 1 RETURNING id"
            ),
            {"q": quote_id},
        )
        await session.commit()
    return str(payment_id)


# --- Otras rutas de aprobación -----------------------------------------------------------------


async def test_approve_simultaneous_returns_409_when_another_advance_is_verified(scenario):
    client, _, _, headers, _ = scenario
    quote_id, yape_id = await _yape_quote(scenario)
    async with scenario[1]() as session:
        await session.execute(
            text(
                "UPDATE payments SET validation_status='REQUIRES_MANUAL_APPROVAL', "
                "manual_review_reason='OVERBOOKED' WHERE id=:p"
            ),
            {"p": yape_id},
        )
        await session.commit()
    assert (await _pay_with_link(scenario, quote_id)).status is ProcessStatus.VERIFIED
    path = f"/api/v1/overrides/payments/{yape_id}/approve-simultaneous"

    approved = await client.post(
        path,
        json={"action": "APPROVE", "notes": "Elenco extra", "resolution_note": "Acordado"},
        headers=headers["ENCARGADO"],
    )
    assert approved.status_code == 409, approved.text
    assert approved.json()["type"].endswith("/advance-already-verified")
    assert await _verified_count(scenario, quote_id) == 1

    # El que sobra se resuelve: rechazado a REFUND_PENDING y luego devuelto.
    rejected = await client.post(
        path, json={"action": "REJECT", "notes": "Pagó con el link"}, headers=headers["ENCARGADO"]
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["validation_status"] == "REFUND_PENDING"


async def test_manual_confirmation_returns_409_when_another_advance_is_verified(scenario):
    client, _, payload, headers, users = scenario
    registered = await register(client, payload, headers["SUPERADMIN"])
    assert registered.status_code == 201, registered.text
    quote_id, yape_id = UUID(payload["quote_id"]), registered.json()["payment_id"]
    # Otro adelanto de la misma cotización ya verificado (anterior al Yape del registro).
    async with scenario[1]() as session:
        await session.execute(
            text(
                "INSERT INTO payments (quote_id, concept, payment_method, amount, evidence_path, "
                "validation_status, verified_by_user_id, verified_at, created_at) "
                "SELECT quote_id, 'ADVANCE', 'PLIN', amount, evidence_path, 'VERIFIED', :u, "
                "now(), created_at - interval '1 hour' FROM payments WHERE id=:p"
            ),
            {"p": yape_id, "u": users["ENCARGADO"]},
        )
        await session.commit()

    confirmed = await confirm(client, payload, headers["ENCARGADO"])

    assert confirmed.status_code == 409, confirmed.text
    assert confirmed.json()["type"].endswith("/advance-already-verified")
    assert await _verified_count(scenario, quote_id) == 1
    assert await _scalar(scenario, "SELECT count(*) FROM events WHERE quote_id=:q", q=quote_id) == 0
    assert (
        await _scalar(scenario, "SELECT validation_status FROM payments WHERE id=:p", p=yape_id)
        == "PENDING_VERIFICATION"
    )
