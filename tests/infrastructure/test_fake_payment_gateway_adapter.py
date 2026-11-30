"""Pasarela simulada: el doble que usarán las pruebas de los casos de uso de las fases 3 a 6."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.application.dtos.payment_gateway_dto import PaymentPreferenceRequest
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)


def _request(quote_id: UUID | None = None) -> PaymentPreferenceRequest:
    return PaymentPreferenceRequest(
        quote_id=quote_id or uuid4(),
        amount=Money(Decimal("120.00")),
        description="Adelanto",
        expires_at=NOW + timedelta(hours=24),
    )


async def test_same_quote_gets_the_same_preference() -> None:
    gateway: IPaymentGatewayPort = FakePaymentGatewayAdapter()
    request = _request()
    first = await gateway.create_preference(request)
    again = await gateway.create_preference(request)
    other = await gateway.create_preference(_request())

    assert first == again
    assert other.preference_id != first.preference_id
    assert first.checkout_url.startswith("https://")


async def test_payments_are_found_by_id_and_reference() -> None:
    gateway = FakePaymentGatewayAdapter()
    quote_id = uuid4()
    older = gateway.add_payment(
        quote_id=quote_id, amount=Decimal("120.00"), date_approved=None, status="rejected"
    )
    newer = gateway.add_payment(quote_id=quote_id, amount=Decimal("120.00"), date_approved=NOW)
    gateway.add_payment(quote_id=uuid4(), amount=Decimal("1.00"), date_approved=NOW)

    assert await gateway.get_payment(newer.mp_payment_id) == newer
    assert await gateway.get_payment("404") is None
    assert newer.is_approved and not older.is_approved
    assert await gateway.search_payments(str(quote_id)) == [newer, older]


async def test_expire_preference_moves_the_deadline() -> None:
    gateway = FakePaymentGatewayAdapter()
    created = await gateway.create_preference(_request())
    await gateway.expire_preference(created.preference_id, at=NOW)

    assert gateway.preferences[created.preference_id].expires_at == NOW
    with pytest.raises(PaymentGatewayRejectedError):
        await gateway.expire_preference("missing", at=NOW)


async def test_fail_with_simulates_an_outage() -> None:
    gateway = FakePaymentGatewayAdapter()
    gateway.fail_with = PaymentGatewayUnavailableError("caído")

    with pytest.raises(PaymentGatewayUnavailableError):
        await gateway.create_preference(_request())
    with pytest.raises(PaymentGatewayUnavailableError):
        await gateway.search_payments("x")
    assert gateway.calls == ["create_preference", "search_payments"]
    assert gateway.preferences == {}
