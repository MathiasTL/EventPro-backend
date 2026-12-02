"""Puntos de la revisión del PR #64 que Mathias dejó sin verificar (sin corregir todavía).

Cada prueba reproduce un punto. Las marcadas ``xfail(strict=True)`` confirman un problema real:
fallan hoy y, cuando se corrija, pasarán y ``strict`` obligará a quitar la marca. Los puntos 4 y
5 se reproducen sobre PostgreSQL en ``tests/integration/test_review_open_points.py``.
"""

import asyncio
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.bot_input import normalize, says_already_paid
from app.application.use_cases.bot.payment_notifications import BotPaymentNotifier
from app.application.use_cases.payment.poll_mercado_pago_payments import (
    DEFAULT_BATCH_SIZE,
    PollMercadoPagoPayments,
)
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.infrastructure.adapters.primary.web.schemas.override_schemas import (
    OverbookedDecisionRequest,
)
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from tests.application.bot_support import CONVERSATION_ID, HAPPY_PATH, BotHarness
from tests.mercado_pago_support import (
    ADVANCE,
    NOW,
    FixedClock,
    InMemoryMercadoPagoUnitOfWork,
    make_link,
    make_quote,
)

GRACE = timedelta(minutes=5)
DOCS = Path(__file__).parents[2] / "Docs"


def _process(gateway: FakePaymentGatewayAdapter, uow: InMemoryMercadoPagoUnitOfWork) -> Any:
    return ProcessMercadoPagoPayment(gateway, uow, FixedClock())


def _poll(gateway: FakePaymentGatewayAdapter, uow: InMemoryMercadoPagoUnitOfWork) -> Any:
    return PollMercadoPagoPayments(gateway, uow, _process(gateway, uow), FixedClock(), grace=GRACE)


def _recorded(uow: InMemoryMercadoPagoUnitOfWork, mp_payment_id: str) -> bool:
    return any(p.mp_payment_id == mp_payment_id for p in uow.state.payments.values())


# --- 1. Pago sobre un link anulado -----------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 1: list_pollable solo recorre links ACTIVE; un pago hecho en la carrera de la "
    "anulación (o con el vencimiento de la preferencia fallido) no lo encuentra el cron.",
)
async def test_1_the_cron_finds_a_payment_made_on_a_voided_link() -> None:
    quote = make_quote()
    link = make_link(quote)
    link.void(NOW - timedelta(minutes=10))
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=link)
    gateway = FakePaymentGatewayAdapter()
    # Aprobado antes del vencimiento del link: el pago es válido (4.8) y está cobrado.
    remote = gateway.add_payment(
        quote_id=quote.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=5)
    )

    await _poll(gateway, uow).execute()

    assert _recorded(uow, remote.mp_payment_id)


@pytest.mark.xfail(
    strict=True,
    reason="Punto 1: tras el aviso de link anulado el menú queda en ALTERNATIVES y 'ya pagué' no "
    "consulta Mercado Pago.",
)
async def test_1_already_paid_after_the_void_notice_checks_mercado_pago() -> None:
    bot = BotHarness(payments=True)
    await bot.run(*HAPPY_PATH)
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    await BotPaymentNotifier(
        unit_of_work=bot._unit_of_work, sessions=bot.sessions
    ).notify_voided_links([UUID(str(stored["quote_id"]))])
    assert bot.payment_check is not None

    await bot.say("ya pagué")

    assert bot.payment_check.calls != []


# --- 2. Más links que el lote del cron -------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 2: list_pollable ordena por expires_at y toma 50; los mismos 50 se repiten en "
    "cada ciclo y el link que vence más tarde no se consulta hasta que esos venzan.",
)
async def test_2_a_link_beyond_the_batch_is_polled_within_a_few_cycles() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quotes = [make_quote() for _ in range(DEFAULT_BATCH_SIZE + 1)]
    for index, quote in enumerate(quotes):
        uow.add_quote(
            quote, link=make_link(quote, expires_at=NOW + timedelta(hours=1, minutes=index))
        )
    gateway = FakePaymentGatewayAdapter()
    newest = quotes[-1]
    remote = gateway.add_payment(
        quote_id=newest.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=1)
    )

    poll = _poll(gateway, uow)
    for _ in range(3):
        await poll.execute()

    assert _recorded(uow, remote.mp_payment_id)


# --- 3. Interrupción después del commit ------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 3: el contrato y la anulación corren tras el commit en el mismo proceso; un "
    "reintento ve ALREADY_PROCESSED y no los repite.",
)
async def test_3_a_retry_after_an_interruption_issues_the_contract_and_voids_links() -> None:
    quote = make_quote()
    rival = make_quote(package_id=quote.package_id)
    uow = InMemoryMercadoPagoUnitOfWork()
    uow.add_quote(quote, link=make_link(quote))
    uow.add_quote(rival, link=make_link(rival, preference_id="pref-rival"))
    gateway = FakePaymentGatewayAdapter()
    clock = FixedClock()
    process = ProcessMercadoPagoPayment(
        gateway, uow, clock, VoidConflictingPaymentLinks(uow, gateway, clock)
    )
    remote = gateway.add_payment(
        quote_id=quote.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=1)
    )
    # El worker se corta (timeout o reinicio) justo al emitir el contrato, ya confirmado el pago.
    uow.contracts.issue_for_event.side_effect = [asyncio.CancelledError(), None]
    with pytest.raises(asyncio.CancelledError):
        await process.execute(remote.mp_payment_id)
    # El evento nuevo deja al rival (mismo paquete y horario) sin cupo.
    for quote_id in (quote.id, rival.id):
        uow.state.availability[quote_id] = AvailabilityStatus.CONFLICT

    retried = await process.execute(remote.mp_payment_id)

    assert retried.status is ProcessStatus.ALREADY_PROCESSED
    assert uow.contracts.issue_for_event.await_count == 2
    assert uow.state.links[rival.id].status.value == "VOIDED"


# --- 6. resolution_note (contrato de la API) ---------------------------------------------------


def test_6_the_api_accepts_resolution_note_and_rejects_unknown_fields() -> None:
    """Pasa: documenta lo que espera la API. El 409 sin nota lo prueba la integración
    ``test_conflict_payment_needs_a_resolution_note_to_be_approved``."""

    request = OverbookedDecisionRequest.model_validate(
        {"action": "APPROVE", "notes": "Revisado", "resolution_note": "Acordado con el cliente"}
    )
    assert request.resolution_note == "Acordado con el cliente"
    with pytest.raises(PydanticValidationError):
        OverbookedDecisionRequest.model_validate(
            {"action": "APPROVE", "resolution_note": "x" * 1001}
        )
    with pytest.raises(PydanticValidationError):
        OverbookedDecisionRequest.model_validate({"action": "APPROVE", "nota": "campo extra"})


# --- 7. "Ya pagué" -----------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 7: con Mercado Pago desactivado 'ya pagué' responde PAYMENT_NOT_REFLECTED (y a "
    "la segunda deriva); en develop respondía ALREADY_PAID.",
)
async def test_7_without_mercado_pago_already_paid_answers_as_in_develop() -> None:
    bot = BotHarness()  # sin link de pago: Mercado Pago desactivado
    await bot.run(*HAPPY_PATH, "1")

    assert await bot.say("ya pagué") == texts.ALREADY_PAID


@pytest.mark.xfail(strict=True, reason="Punto 7: la expresión de 'ya pagué' ignora la negación.")
@pytest.mark.parametrize(
    "text",
    ["todavía no he pagado", "aún no pagué", "cancelé la reserva"],
)
def test_7_negations_and_other_meanings_are_not_an_already_paid(text: str) -> None:
    assert says_already_paid(normalize(text)) is False


# --- 9. Documentación de develop (PR #44) ------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="Punto 9: la API y la matriz RBAC fusionadas en develop aún dejan las rutas 'a definir "
    "por el constructor' que el código ya definió.",
)
def test_9_the_api_docs_name_the_routes_the_code_defines() -> None:
    api = (DOCS / "04-api" / "01-especificacion-endpoints-rest.md").read_text(encoding="utf-8")
    rbac = (DOCS / "04-api" / "02-matriz-rbac-y-seguridad.md").read_text(encoding="utf-8")
    for text in (api, rbac):
        assert "a definir por el constructor" not in text
        assert "/webhooks/mercado-pago" in text
        assert "attention=true" in text
