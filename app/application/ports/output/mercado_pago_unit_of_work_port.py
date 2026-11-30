"""Unidad de trabajo del cobro con Mercado Pago (spec 10): una transacción por paso.

El aviso de Mercado Pago, la consulta periódica y "ya pagué" corren fuera de HTTP, así que no hay
una sesión por petición que confirme sola. Cada paso abre su propia transacción y las llamadas a
Mercado Pago quedan siempre fuera de ella, para no retener candados durante la red.
"""

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass

from app.application.ports.output.availability_port import IAvailabilityPort
from app.application.ports.output.catalog_read_port import ICatalogReadPort
from app.application.ports.output.contract_port import IContractIssuer
from app.application.ports.output.payment_link_repository_port import IPaymentLinkRepositoryPort
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.application.ports.output.quote_client_messages_port import IQuoteClientMessagesPort
from app.application.ports.output.quote_event_port import (
    IQuoteEventProvisioner,
    IQuoteEventStore,
)
from app.application.ports.output.quote_repository_port import IQuoteRepositoryPort
from app.application.services.audit_service import AuditService


@dataclass(frozen=True)
class MercadoPagoTransaction:
    """Repositorios y servicios que comparten una misma transacción."""

    payments: IPaymentRepositoryPort
    payment_links: IPaymentLinkRepositoryPort
    quotes: IQuoteRepositoryPort
    # ``lock_quote`` toma el candado global de disponibilidad y la fila de la cotización.
    quote_store: IQuoteEventStore
    quote_events: IQuoteEventProvisioner
    contracts: IContractIssuer
    audit: AuditService
    availability: IAvailabilityPort
    catalog: ICatalogReadPort
    # Respuesta al cliente en el outbox, en la misma transacción que registra el pago (4.9):
    # así no se pierde si el trabajo se corta después del commit. ``None``: no se avisa.
    client_messages: IQuoteClientMessagesPort | None = None


# Abre la unidad de trabajo: confirma al salir sin error y revierte si el bloque falla.
MercadoPagoUnitOfWork = Callable[[], AbstractAsyncContextManager[MercadoPagoTransaction]]
