"""Dobles y un cliente simulado para probar el bot de WhatsApp sin infraestructura."""

from collections.abc import AsyncIterator, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from app.application.dtos.catalog_dto import (
    ExtraDTO,
    InventoryRequirementDTO,
    PackageReadDTO,
    ThemeDTO,
)
from app.application.dtos.gateway_event_dto import (
    GatewayEventOutcome,
    IncomingClientMessage,
    MessageDetails,
)
from app.application.dtos.messaging_dto import (
    AttachmentContent,
    ConversationStatus,
    ConversationSummary,
    MessageAttachment,
)
from app.application.dtos.payment_attention_dto import PaymentAttention
from app.application.dtos.payment_link_dto import (
    NoLinkReason,
    PaymentCheckResult,
    PaymentCheckStatus,
    PaymentLinkResult,
)
from app.application.ports.output.bot_unit_of_work_port import BotTransaction
from app.application.ports.output.catalog_read_port import ICatalogReadPort
from app.application.ports.output.conversation_link_repository_port import (
    IConversationLinkRepositoryPort,
)
from app.application.ports.output.language_model_port import ILanguageModelPort
from app.application.ports.output.messaging_port import IMessagingPort
from app.application.use_cases.bot.agent_engine import ConversationAgent
from app.application.use_cases.bot.bot_handoff import BotHandoffRecorder
from app.application.use_cases.bot.handle_incoming_message import HandleIncomingMessage
from app.application.use_cases.bot.payment_receipt import PaymentReceiptHandler
from app.application.use_cases.messaging.enqueue_message import EnqueueMessage
from app.domain.entities.client import Client
from app.domain.entities.payment import PaymentValidationStatus
from app.domain.entities.payment_link import PaymentLink
from app.domain.entities.quote import QuoteStatus
from app.domain.exceptions.quote_exceptions import ClientNotFoundError
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError
from app.domain.exceptions.storage_exceptions import EvidenceValidationError
from app.domain.value_objects.phone_number import PhoneNumber
from app.domain.value_objects.service_category import ServiceCategory
from app.infrastructure.adapters.secondary.cache.in_memory_conversation_session_adapter import (
    InMemoryConversationSessionAdapter,
)
from app.infrastructure.adapters.secondary.events.in_memory_conversation_event_publisher import (
    InMemoryConversationEventPublisher,
)
from app.infrastructure.adapters.secondary.external_services.fake_quote_use_cases import (
    FakeCreateQuote,
    FakePayAdvance,
    FakeQuoteStore,
)
from tests.application.conversation_link_support import InMemoryConversationLinkRepository
from tests.application.inbox_read_support import FakeInboxLookup
from tests.application.outbox_support import FixedClock, InMemoryOutboxStore

CONVERSATION_ID = 7
MAX_RECEIPT_BYTES = 5 * 1024 * 1024
INVALID_RECEIPT = b"not-an-image"
VALID_RECEIPT = b"\x89PNG-receipt"
PHONE = PhoneNumber("+51999111222")


def _id(name: str) -> UUID:
    return uuid5(NAMESPACE_URL, f"eventpro:test-catalog:{name}")


SELVA = ThemeDTO(id=_id("selva"), name="Selva")
SAFARI = ThemeDTO(id=_id("safari"), name="Safari")
OLD_THEME = ThemeDTO(id=_id("old"), name="Retirada", is_active=False)
BASIC = PackageReadDTO(
    id=_id("basic"),
    name="Decoración Básica",
    service_category=ServiceCategory.DECORATION,
    base_price=Decimal("400.00"),
    duration_minutes=120,
    compatible_themes=(SELVA,),
)
PREMIUM = PackageReadDTO(
    id=_id("premium"),
    name="Decoración Premium",
    service_category=ServiceCategory.DECORATION,
    base_price=Decimal("900.00"),
    duration_minutes=180,
    compatible_themes=(SELVA, SAFARI, OLD_THEME),
)
HORA_LOCA = PackageReadDTO(
    id=_id("hora-loca"),
    name="Hora Loca",
    service_category=ServiceCategory.SHOW,
    base_price=Decimal("750.00"),
    duration_minutes=60,
    compatible_themes=(SELVA,),
)
DJ_SET = PackageReadDTO(
    id=_id("dj"),
    name="DJ Fiesta",
    service_category=ServiceCategory.DJ,
    base_price=Decimal("500.00"),
    duration_minutes=240,
)
PHOTOS = ExtraDTO(id=_id("photos"), name="Fotografía", sale_price=Decimal("150.00"))
BALLOONS = ExtraDTO(id=_id("balloons"), name="Globos", sale_price=Decimal("80.00"))


class FakeCatalog(ICatalogReadPort):
    """Catálogo en memoria; solo implementa lo que lee el bot."""

    def __init__(
        self,
        packages: Sequence[PackageReadDTO] = (BASIC, PREMIUM, HORA_LOCA, DJ_SET),
        extras: Sequence[ExtraDTO] = (PHOTOS, BALLOONS),
    ) -> None:
        self.packages = list(packages)
        self.extras = list(extras)

    async def list_packages(self, *, include_inactive: bool = False) -> Sequence[PackageReadDTO]:
        return self.packages

    async def get_package(self, package_id: UUID) -> PackageReadDTO | None:
        return next((p for p in self.packages if p.id == package_id), None)

    async def list_themes(self, *, include_inactive: bool = False) -> Sequence[ThemeDTO]:
        raise NotImplementedError

    async def get_theme(self, theme_id: UUID) -> ThemeDTO | None:
        raise NotImplementedError

    async def list_extras(self, *, include_inactive: bool = False) -> Sequence[ExtraDTO]:
        return self.extras

    async def get_extra(self, extra_id: UUID) -> ExtraDTO | None:
        raise NotImplementedError

    async def get_inventory_requirements(
        self, package_id: UUID
    ) -> Sequence[InventoryRequirementDTO]:
        raise NotImplementedError

    async def are_themes_compatible(self, package_id: UUID, theme_id: UUID) -> bool:
        raise NotImplementedError


class RecordingMessaging:
    """Doble de ``IMessagingPort`` que registra los cambios de estado de conversación."""

    def __init__(self, *, fail: bool = False) -> None:
        self.statuses: list[tuple[int, ConversationStatus]] = []
        self.fail = fail
        self.attachments: dict[int, AttachmentContent] = {}
        self.download_error: Exception | None = None

    async def get_attachment(self, conversation_id: int, attachment_id: int) -> AttachmentContent:
        if self.download_error is not None:
            raise self.download_error
        content = self.attachments.get(attachment_id)
        if content is None:
            raise ResourceNotFoundError("El adjunto no existe")
        return content

    async def get_conversation(self, conversation_id: int) -> ConversationSummary:
        return ConversationSummary(
            conversation_id=conversation_id,
            phone=PHONE,
            status=ConversationStatus.BOT,
            service_window_open=True,
            last_message_at=None,
            contact_name="Ana",
        )

    async def set_conversation_status(
        self, conversation_id: int, status: ConversationStatus
    ) -> None:
        if self.fail:
            raise RuntimeError("gateway caido")
        self.statuses.append((conversation_id, status))


class FakeReceiptStorage:
    """Almacenamiento de comprobantes en memoria: rechaza los bytes ``INVALID_RECEIPT``."""

    def __init__(self) -> None:
        self.stored: dict[str, bytes] = {}
        self.deleted: list[str] = []

    def max_bytes(self) -> int:
        return MAX_RECEIPT_BYTES

    async def store(self, *, data: bytes, content_type: str, original_filename: str) -> str:
        if data == INVALID_RECEIPT:
            raise EvidenceValidationError("Tipo de archivo no permitido; use JPEG, PNG o WebP")
        path = f"evidence/receipt-{len(self.stored) + 1}.png"
        self.stored[path] = data
        return path

    async def delete(self, evidence_path: str) -> None:
        self.deleted.append(evidence_path)
        self.stored.pop(evidence_path, None)

    async def open(self, evidence_path: str) -> bytes:
        return self.stored[evidence_path]


class FakeCreatePaymentLink:
    """Link de pago en memoria: con ``reason`` en ``None`` crea el link y pasa a PAYMENT_STARTED."""

    def __init__(self, store: FakeQuoteStore) -> None:
        self.store = store
        self.reason: NoLinkReason | None = None
        self.calls: list[UUID] = []

    async def execute(self, quote_id: UUID) -> PaymentLinkResult:
        self.calls.append(quote_id)
        if self.reason is not None:
            return PaymentLinkResult(None, self.reason)
        quote = self.store.get_quote(quote_id)
        quote.status = QuoteStatus.PAYMENT_STARTED
        number = len(self.calls)
        return PaymentLinkResult(
            PaymentLink(
                quote_id=quote_id,
                preference_id=f"pref-{number}",
                checkout_url=f"https://mp.test/checkout?pref_id=pref-{number}",
                expires_at=quote.expires_at,
            )
        )


class FakeCheckPayment:
    """ "Ya pagué" en memoria: responde los resultados en orden; sin más, no encontró el pago."""

    def __init__(self) -> None:
        self.results: list[PaymentCheckResult] = []
        self.calls: list[UUID] = []

    async def execute(self, quote_id: UUID) -> PaymentCheckResult:
        self.calls.append(quote_id)
        if self.results:
            return self.results.pop(0)
        return PaymentCheckResult(PaymentCheckStatus.NOT_FOUND)


class FakeClients:
    """Repositorio de clientes mínimo: el notificador de pagos solo lee el teléfono."""

    def __init__(self, store: FakeQuoteStore) -> None:
        self.store = store

    async def get_by_id(self, client_id: UUID) -> Client | None:
        try:
            stored = self.store.get_client(client_id)
        except ClientNotFoundError:
            return None
        return Client(id=stored.id, phone=PhoneNumber(stored.phone), full_name=stored.full_name)


class FakeRegisterReceipt:
    """Registro del adelanto del bot: guarda las llamadas y puede fallar a pedido."""

    def __init__(self) -> None:
        self.registered: list[tuple[UUID, str]] = []
        self.payment_ids: list[UUID] = []
        self.error: Exception | None = None

    async def execute(self, quote_id: UUID, evidence_path: str) -> UUID:
        if self.error is not None:
            raise self.error
        self.registered.append((quote_id, evidence_path))
        self.payment_ids.append(uuid4())
        return self.payment_ids[-1]


class RecordingAttention:
    """Doble de ``IPaymentAttentionPort``: guarda los avisos al encargado."""

    def __init__(self) -> None:
        self.notices: list[PaymentAttention] = []

    async def notify(self, attention: PaymentAttention) -> None:
        self.notices.append(attention)

    @property
    def reasons(self) -> list[str]:
        return [notice.reason.value for notice in self.notices]


class FakeAdvanceReader:
    """Lectura del adelanto para corregir la sesión: verificado o activo por cotización."""

    def __init__(self) -> None:
        self.verified: set[UUID] = set()
        self.active: dict[UUID, PaymentValidationStatus] = {}

    async def find_verified_advance(self, quote_id: UUID) -> object | None:
        return SimpleNamespace(id=quote_id) if quote_id in self.verified else None

    async def find_active_advance(self, quote_id: UUID) -> object | None:
        status = self.active.get(quote_id)
        return SimpleNamespace(validation_status=status) if status is not None else None


class _LinkUnitOfWork:
    """Unidad de trabajo de vínculos en memoria: confirma al salir sin error y descarta si falla."""

    def __init__(self, repository: InMemoryConversationLinkRepository) -> None:
        self.repository = repository
        self.fail = False
        # Un encargado que toma justo antes de que el bot libere el asignado viejo.
        self.racing_assignee: UUID | None = None

    def __call__(self) -> AbstractAsyncContextManager[IConversationLinkRepositoryPort]:
        return self._open()

    @asynccontextmanager
    async def _open(self) -> AsyncIterator[IConversationLinkRepositoryPort]:
        if self.fail:
            raise RuntimeError("base caida")
        working = InMemoryConversationLinkRepository()
        working.links = deepcopy(self.repository.links)
        real_release = working.release

        async def release(conversation_id: int, expected_assignee: UUID) -> bool:
            if self.racing_assignee is not None:
                working.links[conversation_id].assigned_user_id = self.racing_assignee
            return await real_release(conversation_id, expected_assignee)

        working.release = release  # type: ignore[method-assign]
        yield working
        self.repository.links = working.links


class FakeLock:
    """Doble de ``ICacheLockPort``: registra el uso y puede negar el cerrojo."""

    def __init__(self, *, available: bool = True) -> None:
        self.available = available
        self.events: list[str] = []

    async def acquire(self, key: str, *, ttl_seconds: int, wait_seconds: float = 0.0) -> bool:
        self.events.append("acquire" if self.available else "denied")
        return self.available

    async def release(self, key: str) -> None:
        self.events.append("release")


class BotHarness:
    """Arma el caso de uso sobre fakes y expone un cliente que escribe por turnos."""

    def __init__(
        self,
        *,
        catalog: FakeCatalog | None = None,
        lock: FakeLock | None = None,
        model: ILanguageModelPort | None = None,
        turn_budget_seconds: float = 20.0,
        payments: bool = False,
        payment_handoff: bool = False,
    ) -> None:
        self.outbox = InMemoryOutboxStore()
        self.quotes = FakeQuoteStore()
        self.clock = FixedClock()
        # Con link de pago, las cotizaciones usan el reloj del arnés para que su vencimiento
        # tenga sentido; sin él, los fakes conservan su reloj fijo de siempre.
        quote_clock = self.clock if payments else None
        self.create_quote = FakeCreateQuote(self.quotes, clock=quote_clock)
        self.pay_advance = FakePayAdvance(self.quotes, clock=quote_clock)
        self.payment_link = FakeCreatePaymentLink(self.quotes) if payments else None
        self.payment_check = FakeCheckPayment() if payments else None
        self.clients = FakeClients(self.quotes)
        self.catalog = catalog or FakeCatalog()
        self.sessions = InMemoryConversationSessionAdapter()
        self.messaging = RecordingMessaging()
        self.storage = FakeReceiptStorage()
        self.register_receipt = FakeRegisterReceipt()
        self.create_quote_override: Any = None
        self.links = InMemoryConversationLinkRepository()
        self.link_uow = _LinkUnitOfWork(self.links)
        # Transacciones propias de la derivación: se pueden romper sin afectar el turno.
        self.handoff_link_uow = _LinkUnitOfWork(self.links)
        self.publisher = InMemoryConversationEventPublisher()
        self.attention = RecordingAttention()
        self.advances = FakeAdvanceReader()
        self._counter = 0
        self.use_case = HandleIncomingMessage(
            unit_of_work=self._unit_of_work,
            sessions=self.sessions,
            messaging=cast("IMessagingPort", self.messaging),
            clock=self.clock,
            lock=lock,
            handoffs=BotHandoffRecorder(
                links=self.handoff_link_uow,
                lookup=FakeInboxLookup(),
                messaging=cast("IMessagingPort", self.messaging),
                publisher=self.publisher,
                clock=self.clock,
            ),
            receipts=PaymentReceiptHandler(
                unit_of_work=self._unit_of_work,
                messaging=cast("IMessagingPort", self.messaging),
                storage=self.storage,
            ),
            attention=self.attention,
            payment_handoff=payment_handoff,
            agent=ConversationAgent(
                unit_of_work=self._unit_of_work,
                model=model,
                clock=self.clock,
                turn_budget_seconds=turn_budget_seconds,
                attention=self.attention,
                payment_handoff=payment_handoff,
            )
            if model is not None
            else None,
        )

    @asynccontextmanager
    async def _unit_of_work(self) -> AsyncIterator[BotTransaction]:
        async with (
            self.outbox.transaction() as repository,
            self.link_uow() as links,
        ):
            yield BotTransaction(
                create_quote=self.create_quote_override or self.create_quote,
                pay_advance=self.pay_advance,
                enqueue_message=EnqueueMessage(repository, self.clock),
                register_receipt=self.register_receipt,
                catalog=self.catalog,
                conversation_links=links,
                create_payment_link=self.payment_link,
                check_payment=self.payment_check,
                clients=self.clients,  # type: ignore[arg-type]
                payments=self.advances,  # type: ignore[arg-type]
            )

    @property
    def sent(self) -> list[str]:
        """Cuerpos de todos los mensajes encolados, en orden."""

        return [str((m.payload or {})["body"]) for m in self.outbox.messages.values()]

    async def say(
        self,
        text: str,
        *,
        status: ConversationStatus = ConversationStatus.BOT,
        private: bool = False,
        message_id: str | None = None,
        attachments: Sequence[MessageAttachment] = (),
    ) -> str:
        """Envía un mensaje del cliente y devuelve lo que el bot respondió (``""`` si nada)."""

        self._counter += 1
        before = len(self.sent)
        event = IncomingClientMessage(
            external_message_id=message_id or f"m{self._counter}",
            conversation_id=CONVERSATION_ID,
            conversation_status=status,
            sender_phone=PHONE,
            content=text,
            is_private=private,
            details=MessageDetails(attachments=attachments),
        )
        self.last_outcome: GatewayEventOutcome = await self.use_case.execute(event)
        return "\n".join(self.sent[before:])

    async def run(self, *answers: str) -> str:
        """Responde en orden y devuelve la última respuesta del bot."""

        reply = ""
        for answer in answers:
            reply = await self.say(answer)
        return reply


# Respuestas de un cliente que cotiza Decoración Premium con temática Selva y dos extras.
HAPPY_PATH = (
    "hola",  # saludo y categorías
    "3",  # Decoración (orden fijo: Shows, DJ, Decoración, Carpas)
    "2",  # Decoración Premium
    "1",  # Selva
    "1,2",  # extras
    "15/11/2026",
    "16:30",
    "1",  # Lima
    "Av. Larco 123, frente al parque",
    "Ana Torres Quispe",
    "2",  # que cotice la movilidad
    "no",  # sin observaciones
)


def receipt_attachment(
    attachment_id: int = 1,
    *,
    file_type: str = "image",
    content_type: str | None = "image/png",
    file_size: int | None = None,
) -> MessageAttachment:
    return MessageAttachment(
        attachment_id=attachment_id,
        file_type=file_type,
        content_type=content_type,
        file_size=file_size,
    )


def add_receipt_file(bot: BotHarness, attachment_id: int = 1, data: bytes = VALID_RECEIPT) -> None:
    """Deja descargable el adjunto ``attachment_id`` de la conversación del bot."""

    bot.messaging.attachments[attachment_id] = AttachmentContent(
        data=data, content_type="image/png", filename="comprobante.png"
    )
