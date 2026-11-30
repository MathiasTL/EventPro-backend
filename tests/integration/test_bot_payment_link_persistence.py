"""Link de pago en la transacción del bot y "ya pagué" sobre PostgreSQL real (spec 10, fase 5)."""

from datetime import UTC, datetime, timedelta
from itertools import count
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.application.dtos.payment_gateway_dto import (
    CreatedPaymentPreference,
    PaymentPreferenceRequest,
)
from app.application.dtos.payment_link_dto import NoLinkReason, PaymentCheckStatus
from app.application.use_cases.payment.check_mercado_pago_payment import CheckMercadoPagoPayment
from app.application.use_cases.payment.create_payment_link import CreatePaymentLink
from app.domain.entities.conversation_link import ConversationLink
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.system_clock_adapter import (
    SystemClockAdapter,
)
from app.infrastructure.adapters.secondary.persistence.repositories.sqlalchemy_conversation_link_repository import (  # noqa: E501
    SqlAlchemyConversationLinkRepository,
)
from app.infrastructure.adapters.secondary.persistence.session_bound_mercado_pago_unit_of_work import (  # noqa: E501
    SessionBoundMercadoPagoUnitOfWork,
)
from app.infrastructure.di import containers

from .test_manual_booking_flow import scenario as scenario_fixture
from .test_mercado_pago_processing import _approved, _quote, _scalar, _use_case

scenario = scenario_fixture
pytestmark = pytest.mark.integration


def _gateway() -> FakePaymentGatewayAdapter:
    """La base es compartida por el módulo: las preferencias no deben repetirse entre pruebas."""

    gateway = FakePaymentGatewayAdapter()
    gateway._ids = count(uuid4().int % 10**12)  # type: ignore[attr-defined]
    return gateway


def _link_use_case(session: Any, gateway: Any) -> CreatePaymentLink:
    return CreatePaymentLink(
        gateway,
        SessionBoundMercadoPagoUnitOfWork(session, containers.build_mercado_pago_transaction),
        SystemClockAdapter(),
    )


async def test_the_link_commits_with_the_bot_turn(scenario: Any) -> None:
    quote_id = await _quote(scenario, with_link=False, status="SENT")
    gateway = _gateway()

    async with scenario[1]() as session, session.begin():
        result = await _link_use_case(session, gateway).execute(quote_id)
        assert result.link is not None
        # Antes del commit, otra sesión todavía no ve nada.
        assert (
            await _scalar(
                scenario, "SELECT count(*) FROM quote_payment_links WHERE quote_id=:q", q=quote_id
            )
            == 0
        )

    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
        "PAYMENT_STARTED"
    )
    assert (
        await _scalar(
            scenario, "SELECT preference_id FROM quote_payment_links WHERE quote_id=:q", q=quote_id
        )
        == result.link.preference_id
    )


async def test_the_link_is_discarded_if_the_bot_turn_rolls_back(scenario: Any) -> None:
    quote_id = await _quote(scenario, with_link=False, status="SENT")

    with pytest.raises(RuntimeError):
        async with scenario[1]() as session, session.begin():
            assert (await _link_use_case(session, _gateway()).execute(quote_id)).created
            raise RuntimeError("falla del resto del turno")

    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == "SENT"
    assert (
        await _scalar(
            scenario, "SELECT count(*) FROM quote_payment_links WHERE quote_id=:q", q=quote_id
        )
        == 0
    )


class _RepeatedPreferenceGateway(FakePaymentGatewayAdapter):
    """Devuelve una preferencia ya usada por otro link: el INSERT viola la restricción única."""

    def __init__(self, preference_id: str) -> None:
        super().__init__()
        self._preference_id = preference_id

    async def create_preference(
        self, request: PaymentPreferenceRequest
    ) -> CreatedPaymentPreference:
        return CreatedPaymentPreference(self._preference_id, "https://mp.test/checkout?x=1")


async def test_a_database_error_in_the_link_keeps_the_bot_turn_healthy(scenario: Any) -> None:
    taken = await _quote(scenario)  # su link usa la preferencia pref-<id>
    quote_id = await _quote(scenario, with_link=False, status="SENT")
    gateway = _RepeatedPreferenceGateway(f"pref-{taken.hex}")
    marker = f"turno-{uuid4().hex[:8]}"

    async with scenario[1]() as session, session.begin():
        result = await _link_use_case(session, gateway).execute(quote_id)
        assert result.reason is NoLinkReason.UNEXPECTED_ERROR
        # La transacción del bot sigue usable: el resumen y el resto del turno se confirman.
        await session.execute(
            text("UPDATE quotes SET observations=:m WHERE id=:q"), {"m": marker, "q": quote_id}
        )

    assert await _scalar(scenario, "SELECT observations FROM quotes WHERE id=:q", q=quote_id) == (
        marker
    )
    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == "SENT"


async def test_already_paid_finds_and_processes_the_payment(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    gateway = FakePaymentGatewayAdapter()
    await _approved(scenario, gateway, quote_id)
    uow = containers.get_mercado_pago_unit_of_work()
    check = CheckMercadoPagoPayment(gateway, _use_case(gateway), uow, SystemClockAdapter())

    result = await check.execute(quote_id)
    again = await check.execute(quote_id)

    assert result.status is PaymentCheckStatus.APPROVED
    assert again.status is PaymentCheckStatus.ALREADY_APPROVED
    assert await _scalar(scenario, "SELECT status FROM quotes WHERE id=:q", q=quote_id) == (
        "CONVERTED"
    )
    assert (
        await _scalar(scenario, "SELECT count(*) FROM payments WHERE quote_id=:q", q=quote_id) == 1
    )


async def test_already_paid_without_payment_reports_an_open_quote(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    uow = containers.get_mercado_pago_unit_of_work()
    gateway = FakePaymentGatewayAdapter()
    check = CheckMercadoPagoPayment(gateway, _use_case(gateway), uow, SystemClockAdapter())
    result = await check.execute(quote_id)
    assert result.status is PaymentCheckStatus.NOT_FOUND and result.quote_expired is False


async def test_find_by_quote_id_returns_the_latest_link(scenario: Any) -> None:
    quote_id = await _quote(scenario)
    now = datetime.now(UTC)
    # Un rango propio: otras pruebas del módulo crean conversaciones con ids bajos.
    base = 1_500_000_000 + uuid4().int % 100_000_000
    first_id, second_id = base, base + 1
    # Una transacción por vínculo y horas distintas: dos datetime.now() seguidos pueden
    # coincidir (resolución del reloj en Windows) y el orden quedaría empatado.
    for offset, conversation_id in enumerate((first_id, second_id)):
        async with scenario[1]() as session, session.begin():
            repository = SqlAlchemyConversationLinkRepository(session)
            link = await repository.ensure(conversation_id, None, now)
            link.link_quote(quote_id, at=now + timedelta(seconds=offset))
            await repository.save(link)
    async with scenario[1]() as session:
        repository = SqlAlchemyConversationLinkRepository(session)
        found = await repository.find_by_quote_id(quote_id)
        missing = await repository.find_by_quote_id(uuid4())
    assert isinstance(found, ConversationLink)
    assert found.chatwoot_conversation_id == second_id
    assert missing is None


async def test_the_bot_transaction_carries_the_payment_ports(scenario: Any) -> None:
    async with scenario[1]() as session:
        tx = containers.build_bot_transaction(session)
    assert isinstance(tx.create_payment_link, CreatePaymentLink)
    assert tx.check_payment is containers.get_check_mercado_pago_payment_use_case()
