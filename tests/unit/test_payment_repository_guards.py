"""Guardas del repositorio de pagos que no necesitan base de datos."""

from decimal import Decimal
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.domain.entities.payment import Payment, PaymentConcept, PaymentMethod
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_payment_repository import (  # noqa: E501
    SqlAlchemyPaymentRepository,
)


async def test_insert_if_absent_only_accepts_mercado_pago_payments() -> None:
    session = AsyncMock()
    yape = Payment(
        quote_id=uuid4(),
        concept=PaymentConcept.ADVANCE,
        payment_method=PaymentMethod.YAPE,
        amount=Money(Decimal("10.00")),
        evidence_path="evidence/yape.png",
    )
    with pytest.raises(ValueError, match="mp_payment_id"):
        await SqlAlchemyPaymentRepository(session).insert_if_absent(yape)
    session.scalar.assert_not_awaited()
