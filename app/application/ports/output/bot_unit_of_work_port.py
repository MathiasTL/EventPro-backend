"""Unidad de trabajo del bot de WhatsApp: una transacción que comparten sus casos de uso.

Fuera de HTTP no hay una sesión por petición que confirme sola (spec 08, sección 2.4). El bot
abre una unidad de trabajo por turno de conversación: ``CreateQuote``, ``PayAdvance``,
``RegisterPaymentReceipt`` y ``EnqueueMessage`` leen y escriben con la misma sesión, de modo que
la cotización y su resumen de WhatsApp se confirman juntos o ninguno queda.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from app.application.ports.input.payment_link_port import (
    ICheckPaymentPort,
    ICreatePaymentLinkPort,
)
from app.application.ports.input.payment_receipt_port import IRegisterPaymentReceiptPort
from app.application.ports.input.quote_create_port import ICreateQuotePort
from app.application.ports.input.quote_lifecycle_port import IPayAdvancePort
from app.application.ports.output.catalog_read_port import ICatalogReadPort
from app.application.ports.output.client_repository_port import IClientRepositoryPort
from app.application.ports.output.conversation_link_repository_port import (
    IConversationLinkRepositoryPort,
)
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.application.use_cases.messaging.enqueue_message import EnqueueMessage


@dataclass(frozen=True)
class BotTransaction:
    """Casos de uso y lecturas que el bot ejecuta dentro de una misma transacción."""

    create_quote: ICreateQuotePort
    pay_advance: IPayAdvancePort
    enqueue_message: EnqueueMessage
    register_receipt: IRegisterPaymentReceiptPort
    catalog: ICatalogReadPort
    # El vínculo con la cotización se confirma o revierte con ella (spec 09, 6.2).
    conversation_links: IConversationLinkRepositoryPort
    # Link de Mercado Pago en la misma transacción que la cotización (spec 10); ``None`` si el
    # entorno no lo ofrece, y el bot sigue con el camino manual.
    create_payment_link: ICreatePaymentLinkPort | None = None
    # "Ya pagué": consulta y procesa en transacciones propias, no en la del turno.
    check_payment: ICheckPaymentPort | None = None
    # Teléfono del cliente para responderle fuera de su turno (pago por webhook o cron).
    clients: IClientRepositoryPort | None = None
    # Lectura del adelanto: corrige la sesión si el aviso de un pago no la llegó a actualizar.
    payments: IPaymentRepositoryPort | None = None


# Abre la unidad de trabajo: confirma al salir sin error y revierte si el bloque falla.
BotUnitOfWork = Callable[[], AbstractAsyncContextManager[BotTransaction]]
