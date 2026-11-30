from collections.abc import Sequence
from typing import Protocol
from uuid import UUID

from app.application.dtos.payment_process_dto import ProcessOutcome


class IPaymentNotifierPort(Protocol):
    """Responde al cliente por WhatsApp cuando su pago se procesó fuera de su turno (spec 10).

    Lo usan el webhook y la consulta periódica. Nunca lanza: una falla se registra y el pago,
    ya confirmado, no se revierte.
    """

    async def notify_outcome(self, outcome: ProcessOutcome) -> None:
        """Avisa al pagador solo si este procesamiento registró el pago; nunca si ya existía."""

    async def notify_voided_links(self, quote_ids: Sequence[UUID]) -> None:
        """Avisa a cada cliente que su horario ya no está disponible (link anulado, 4.4)."""
