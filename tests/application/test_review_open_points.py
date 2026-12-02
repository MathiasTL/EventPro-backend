"""Puntos de la revisión del PR #64 que Mathias dejó sin verificar.

Cada prueba reproduce un punto; el 1, el 2, el 3 y el 7 ya están corregidos. Las marcadas
``xfail(strict=True)`` confirman un problema real: fallan hoy y, cuando se corrija, pasarán y
``strict`` obligará a quitar la marca. Los puntos 4 y 5 se reproducen sobre PostgreSQL en
``tests/integration/test_review_open_points.py``.
"""

import asyncio
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.payment_link_dto import PaymentCheckResult, PaymentCheckStatus
from app.application.dtos.payment_process_dto import ProcessOutcome
from app.application.services.payment_attention_notifier import PaymentAttentionNotifier
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.bot.agent_prompt import build_system_prompt
from app.application.use_cases.bot.agent_session import AgentSession
from app.application.use_cases.bot.bot_input import normalize, says_already_paid
from app.application.use_cases.bot.bot_session import BotSession, BotStep
from app.application.use_cases.bot.payment_notifications import BotPaymentNotifier
from app.application.use_cases.payment.poll_mercado_pago_payments import (
    DEFAULT_BATCH_SIZE,
    RECOVERY_WINDOW,
    PollMercadoPagoPayments,
)
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.domain.entities.payment import ManualReviewReason, PaymentValidationStatus
from app.domain.entities.quote import QuoteStatus
from app.infrastructure.adapters.primary.web.schemas.override_schemas import (
    OverbookedDecisionRequest,
)
from app.infrastructure.adapters.secondary.events.in_memory_conversation_event_publisher import (  # noqa: E501
    InMemoryConversationEventPublisher,
)
from app.infrastructure.adapters.secondary.external_services.fake_payment_gateway_adapter import (
    FakePaymentGatewayAdapter,
)
from tests.application.agent_support import ScriptedLanguageModel, call, say
from tests.application.bot_support import (
    CONVERSATION_ID,
    HAPPY_PATH,
    BotHarness,
    RecordingAttention,
)
from tests.application.gateway_event_support import InMemoryDedup
from tests.application.test_conversation_agent import QUOTE_ARGS
from tests.application.test_poll_mercado_pago_payments import RecordingNotifier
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


# --- 1. Pago sobre un link anulado (corregido) -----------------------------------------------


def _voided_quote(uow: InMemoryMercadoPagoUnitOfWork, *, voided_ago: timedelta) -> Any:
    quote = make_quote()
    link = make_link(quote)
    link.void(NOW - voided_ago)
    uow.add_quote(quote, link=link)
    return quote


async def test_1_the_cron_records_a_payment_made_on_a_voided_link_as_conflict() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quote = _voided_quote(uow, voided_ago=timedelta(minutes=10))
    # Otro pago confirmó el horario: el cupo de esta cotización está en conflicto.
    uow.state.availability[quote.id] = AvailabilityStatus.CONFLICT
    gateway = FakePaymentGatewayAdapter()
    # Mercado Pago cobró antes de aplicar el vencimiento de la preferencia anulada.
    remote = gateway.add_payment(
        quote_id=quote.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=5)
    )

    summary = await _poll(gateway, uow).execute()

    assert summary.checked == 1 and summary.processed == 1
    (payment,) = uow.state.payments.values()
    assert payment.mp_payment_id == remote.mp_payment_id
    assert payment.validation_status is PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
    assert payment.manual_review_reason is ManualReviewReason.CONFLICT
    assert payment.event_id is None
    assert uow.state.quotes[quote.id].status is QuoteStatus.PAYMENT_STARTED


async def test_1_a_voided_link_is_polled_only_until_its_expiry_plus_the_margin() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    _voided_quote(uow, voided_ago=timedelta(minutes=1))
    beyond = make_quote()
    late_link = make_link(beyond, expires_at=NOW - GRACE - timedelta(seconds=1))
    late_link.void(NOW - timedelta(hours=1))
    uow.add_quote(beyond, link=late_link)
    gateway = FakePaymentGatewayAdapter()

    await _poll(gateway, uow).execute()

    assert gateway.calls.count("search_payments") == 1


async def _voided_menu() -> tuple[BotHarness, UUID]:
    bot = BotHarness(payments=True)
    await bot.run(*HAPPY_PATH)
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    quote_id = UUID(str(stored["quote_id"]))
    await BotPaymentNotifier(
        unit_of_work=bot._unit_of_work, sessions=bot.sessions
    ).notify_voided_links([quote_id])
    return bot, quote_id


async def _menu_step(bot: BotHarness) -> BotStep:
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    session = BotSession.from_dict(stored)
    assert session is not None
    return session.step


async def test_1_already_paid_after_the_void_notice_checks_mercado_pago() -> None:
    bot, quote_id = await _voided_menu()
    assert bot.payment_check is not None
    bot.payment_check.results = [
        PaymentCheckResult(PaymentCheckStatus.CONFIRMING, client_notified=True)
    ]

    await bot.say("ya pagué")

    assert bot.payment_check.calls == [quote_id]
    assert await _menu_step(bot) is BotStep.PAYMENT_IN_REVIEW


async def test_1_already_paid_without_a_payment_keeps_the_alternatives() -> None:
    bot, _ = await _voided_menu()

    reply = await bot.say("ya pagué")

    assert reply.startswith(texts.PAYMENT_NOT_REFLECTED)
    assert texts.OTHER_DATE in reply and texts.TALK_TO_A_PERSON in reply
    assert await _menu_step(bot) is BotStep.ALTERNATIVES
    assert bot.attention.reasons == ["PAYMENT_NOT_FOUND"]
    # Las opciones siguen funcionando.
    assert "fecha" in (await bot.say("1")).lower()


async def test_1_alternatives_without_a_voided_link_do_not_check_payments() -> None:
    """Sin anulación (no hubo cupo al cotizar), ALTERNATIVES no consulta Mercado Pago."""

    bot, _ = await _voided_menu()
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    await bot.sessions.save(CONVERSATION_ID, {**stored, "link_voided": False})
    assert bot.payment_check is not None

    await bot.say("ya pagué")

    assert bot.payment_check.calls == []


async def test_1_a_webhook_payment_after_the_void_moves_the_menu_to_review() -> None:
    bot, quote_id = await _voided_menu()

    await BotPaymentNotifier(unit_of_work=bot._unit_of_work, sessions=bot.sessions).notify_outcome(
        ProcessOutcome(
            ProcessStatus.MANUAL_REVIEW,
            "123",
            quote_id=quote_id,
            payment_id=uuid4(),
            review_reason=ManualReviewReason.CONFLICT,
        )
    )

    assert await _menu_step(bot) is BotStep.PAYMENT_IN_REVIEW


async def test_1_the_agent_checks_the_payment_after_the_void_notice() -> None:
    model = ScriptedLanguageModel(
        [
            call("create_quote", **QUOTE_ARGS),
            say("Paga con el link."),
            call("check_payment"),
            say("Un encargado lo revisa."),
        ]
    )
    bot = BotHarness(model=model, payments=True)
    await bot.say("sí, confirmo")
    stored = await bot.sessions.get(CONVERSATION_ID)
    assert stored is not None
    quote_id = UUID(str(stored["quote_id"]))
    await BotPaymentNotifier(
        unit_of_work=bot._unit_of_work, sessions=bot.sessions
    ).notify_voided_links([quote_id])
    assert bot.payment_check is not None
    bot.payment_check.results = [
        PaymentCheckResult(PaymentCheckStatus.CONFIRMING, client_notified=True)
    ]

    await bot.say("ya pagué")

    assert bot.payment_check.calls == [quote_id]
    agent = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert agent is not None and agent.payment_state == "IN_REVIEW"


def test_1_the_agent_prompt_asks_to_check_after_a_voided_link() -> None:
    prompt = build_system_prompt(date(2026, 12, 1)).replace("\n", " ")
    assert "si su link de pago se anuló" in prompt


# --- 2. Más links que el lote del cron (corregido) -------------------------------------------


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


def _many_links(uow: InMemoryMercadoPagoUnitOfWork, count: int) -> list[Any]:
    quotes = [make_quote() for _ in range(count)]
    for index, quote in enumerate(quotes):
        uow.add_quote(
            quote, link=make_link(quote, expires_at=NOW + timedelta(hours=1, minutes=index))
        )
    return quotes


async def test_2_one_cycle_polls_every_link_beyond_the_batch() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quotes = _many_links(uow, DEFAULT_BATCH_SIZE * 2 + 20)
    gateway = _SearchLog()
    newest = quotes[-1]
    remote = gateway.add_payment(
        quote_id=newest.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=1)
    )

    summary = await _poll(gateway, uow).execute()

    assert summary.checked == len(quotes) and summary.pending is False
    assert sorted(gateway.searched) == sorted(str(quote.id) for quote in quotes)
    assert _recorded(uow, remote.mp_payment_id)


async def test_2_without_time_the_next_cycle_continues_where_it_stopped() -> None:
    uow = InMemoryMercadoPagoUnitOfWork()
    quotes = _many_links(uow, DEFAULT_BATCH_SIZE + 30)
    gateway = _SearchLog()
    # Cada ciclo alcanza para 45 búsquedas: hacen falta dos.
    poll = PollMercadoPagoPayments(
        gateway,
        uow,
        _process(gateway, uow),
        FixedClock(),
        grace=GRACE,
        time_budget=timedelta(seconds=45),
        monotonic=gateway.ticks,
    )

    first = await poll.execute()
    second = await poll.execute()

    assert (first.checked, first.pending) == (45, True)
    assert (second.checked, second.pending) == (45, True)
    # Entre los dos ciclos se consultaron todos y el segundo empezó por los que faltaban.
    assert {str(quote.id) for quote in quotes} <= set(gateway.searched)
    assert set(gateway.searched[45:80]).isdisjoint(gateway.searched[:45])


# --- 3. Interrupción después del commit (corregido) -------------------------------------------


class _Interrupted:
    """Pago verificado cuyo proceso se cortó al emitir el contrato, con un rival en el horario."""

    def __init__(self) -> None:
        self.quote = make_quote()
        self.rival = make_quote(package_id=self.quote.package_id)
        self.uow = InMemoryMercadoPagoUnitOfWork()
        self.uow.add_quote(self.quote, link=make_link(self.quote))
        self.uow.add_quote(self.rival, link=make_link(self.rival, preference_id="pref-rival"))
        self.gateway = FakePaymentGatewayAdapter()
        self.clock = FixedClock()
        self.attention = RecordingAttention()
        self.process = ProcessMercadoPagoPayment(
            self.gateway,
            self.uow,
            self.clock,
            VoidConflictingPaymentLinks(self.uow, self.gateway, self.clock),
            attention=self.attention,
        )
        self.remote = self.gateway.add_payment(
            quote_id=self.quote.id, amount=ADVANCE, date_approved=NOW - timedelta(minutes=1)
        )

    async def cut(self) -> None:
        # El worker se corta (timeout o reinicio) al emitir el contrato, ya confirmado el pago.
        self.uow.contracts.issue_for_event.side_effect = [asyncio.CancelledError(), None]
        with pytest.raises(asyncio.CancelledError):
            await self.process.execute(self.remote.mp_payment_id)
        # El evento nuevo deja al rival (mismo paquete y horario) sin cupo.
        for quote_id in (self.quote.id, self.rival.id):
            self.uow.state.availability[quote_id] = AvailabilityStatus.CONFLICT

    def poller(self, notifier: Any = None) -> PollMercadoPagoPayments:
        return PollMercadoPagoPayments(
            self.gateway, self.uow, self.process, self.clock, grace=GRACE, notifier=notifier
        )

    @property
    def payment(self) -> Any:
        (payment,) = self.uow.state.payments.values()
        return payment


async def test_3_a_retry_after_an_interruption_issues_the_contract_and_voids_links() -> None:
    case = _Interrupted()
    await case.cut()

    retried = await case.process.execute(case.remote.mp_payment_id)

    assert retried.status is ProcessStatus.ALREADY_PROCESSED
    assert retried.contract_issued is True
    assert retried.voided_quote_ids == (case.rival.id,)
    assert case.uow.contracts.issue_for_event.await_count == 2
    assert case.uow.state.links[case.rival.id].status.value == "VOIDED"
    assert case.attention.notices == []


async def test_3_the_cron_recovers_the_cut_without_duplicating_the_contract() -> None:
    case = _Interrupted()
    await case.cut()
    notifier = RecordingNotifier()
    poller = case.poller(notifier)

    first = await poller.execute()
    second = await poller.execute()

    assert first.recovered == 1 and second.recovered == 0
    # Un intento cortado y una sola emisión: el segundo ciclo ya no lo toca.
    assert case.uow.contracts.issue_for_event.await_count == 2
    assert case.payment.event_id in case.uow.state.contracted
    assert case.uow.state.links[case.rival.id].status.value == "VOIDED"
    assert notifier.voided == [case.rival.id]
    # Un webhook repetido después tampoco emite otra vez.
    await case.process.execute(case.remote.mp_payment_id)
    assert case.uow.contracts.issue_for_event.await_count == 2


async def test_3_an_already_processed_payment_with_contract_is_not_resumed() -> None:
    case = _Interrupted()
    await case.process.execute(case.remote.mp_payment_id)

    again = await case.process.execute(case.remote.mp_payment_id)

    assert again.status is ProcessStatus.ALREADY_PROCESSED
    assert again.contract_issued is False and again.voided_quote_ids == ()
    assert case.uow.contracts.issue_for_event.await_count == 1


async def test_3_payments_older_than_the_window_are_not_recovered() -> None:
    case = _Interrupted()
    await case.cut()
    case.payment.verified_at = NOW - RECOVERY_WINDOW - timedelta(seconds=1)

    summary = await case.poller().execute()

    assert summary.recovered == 0
    assert case.uow.contracts.issue_for_event.await_count == 1


async def test_3_a_contract_that_fails_again_is_reported_once() -> None:
    case = _Interrupted()
    dedup = InMemoryDedup()
    publisher = InMemoryConversationEventPublisher()
    case.process = ProcessMercadoPagoPayment(
        case.gateway,
        case.uow,
        case.clock,
        attention=PaymentAttentionNotifier(publisher, dedup=dedup),
    )
    case.uow.contracts.issue_for_event.side_effect = RuntimeError("PDF caído")

    first = await case.process.execute(case.remote.mp_payment_id)
    poller = case.poller()
    for _ in range(2):
        await poller.execute()
    await case.process.execute(case.remote.mp_payment_id)

    assert first.contract_issued is False
    assert case.uow.contracts.issue_for_event.await_count == 4
    events = [event for event in publisher.events if event.data.get("reason") == "CONTRACT_FAILED"]
    assert len(events) == 1
    assert list(dedup.keys) == [f"CONTRACT_FAILED:contract:{case.payment.id}"]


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


async def test_7_without_mercado_pago_already_paid_answers_as_in_develop() -> None:
    bot = BotHarness()  # sin link de pago: Mercado Pago desactivado
    await bot.run(*HAPPY_PATH, "1")

    # Como en develop: ni "no se refleja", ni aviso al encargado, ni derivación a la segunda.
    assert await bot.say("ya pagué") == texts.ALREADY_PAID
    assert await bot.say("ya pagué") == texts.ALREADY_PAID
    assert bot.attention.notices == []
    assert bot.messaging.statuses == []
    stored = BotSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert stored is not None and stored.step is BotStep.PAID and stored.payment_checks == 0


async def test_7_the_agent_without_mercado_pago_answers_as_in_develop() -> None:
    model = ScriptedLanguageModel(
        [
            call("create_quote", **QUOTE_ARGS),
            say("Te envío los datos de pago."),
            call("check_payment"),
            say("Quedo atento."),
        ]
    )
    bot = BotHarness(model=model)  # sin Mercado Pago
    await bot.say("sí, confirmo")

    reply = await bot.say("ya pagué")

    assert texts.ALREADY_PAID in reply
    assert texts.PAYMENT_NOT_REFLECTED not in reply
    assert bot.attention.notices == []
    assert bot.messaging.statuses == []
    agent = AgentSession.from_dict(await bot.sessions.get(CONVERSATION_ID) or {})
    assert agent is not None and agent.payment_checks == 0 and agent.payment_state is None


@pytest.mark.parametrize(
    "text",
    [
        "ya pagué",
        "Listo, pagué",
        "ya pagamos el adelanto",
        "ya está pagado",
        "ya hice el pago",
        "hicimos la transferencia",
        "ya realicé el depósito",
        "ya transferí",
        "ya yapeé",
        "deposité hace un rato",
        "ya está el pago",
        "no, ya pagué",
        "ya pagué pero no me llegó la confirmación",
        "ya pagué, no pude enviar la captura",
    ],
)
def test_7_already_paid_phrases_are_recognized(text: str) -> None:
    assert says_already_paid(normalize(text)) is True


@pytest.mark.parametrize(
    "text",
    [
        "todavía no he pagado",
        "Aún no pagué",
        "no he pagado",
        "no pude pagar",
        "no pudimos pagar todavía",
        "todavía no hice el pago",
        "no está pagado",
        "nunca pagué nada",
        "no lo he pagado aún",
        "cancelé la reserva",
        "cancelamos el evento",
        "ya pago mañana",
        "voy a pagar con el link",
        "¿cómo pago?",
    ],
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
