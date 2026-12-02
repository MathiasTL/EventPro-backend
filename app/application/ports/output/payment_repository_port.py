from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Protocol
from uuid import UUID

from app.application.dtos.payment_dto import PaymentFilters, QuoteApprovalFacts
from app.domain.entities.payment import Payment


class IPaymentRepositoryPort(Protocol):
    async def save(self, payment: Payment) -> Payment:
        """Inserta o actualiza el agregado Payment."""

    async def get_by_id(self, payment_id: UUID) -> Payment | None:
        """Devuelve el pago o None."""

    async def list_for_payment(self, filters: PaymentFilters) -> Sequence[Payment]:
        """Pagos del bandeja de verificación/auditoría."""

    async def count_for_payment(self, filters: PaymentFilters) -> int:
        """Total de pagos que cumplen los filtros."""

    async def find_active_advance(self, quote_id: UUID) -> Payment | None:
        """Adelanto en verificación, pendiente de aprobación manual o refund pendiente."""

    async def find_verified_advance(self, quote_id: UUID) -> Payment | None:
        """Adelanto ya verificado de la cotización, si existe (duplicados, spec 10 4.9)."""

    async def get_by_mp_payment_id(self, mp_payment_id: str) -> Payment | None:
        """Pago registrado con ese id de Mercado Pago, si existe."""

    async def quote_approval_facts(
        self, quote_ids: Iterable[UUID]
    ) -> Mapping[UUID, QuoteApprovalFacts]:
        """Estado, evento y adelanto verificado de cada cotización (si existe), en una consulta."""

    async def lacks_contract(self, event_id: UUID) -> bool:
        """El evento espera la firma y no tiene contrato emitido (``ISSUED`` o ``SIGNED``).

        Un pago de Mercado Pago verificado cuyo proceso se cortó después del commit queda así:
        hay que emitir el contrato (punto 3 de la revisión del PR #64).
        """

    async def list_verified_mercado_pago_without_contract(
        self, *, since: datetime, limit: int
    ) -> Sequence[Payment]:
        """Pagos ``MERCADO_PAGO`` verificados desde ``since`` cuyo evento cumple ``lacks_contract``.

        Los más antiguos primero; los recupera la consulta periódica.
        """

    async def insert_if_absent(self, payment: Payment) -> bool:
        """Inserta el pago salvo que ya exista otro con su ``mp_payment_id``.

        Devuelve ``False`` sin escribir si ya existía (idempotencia, spec 10 4.9). Si otra
        transacción insertó el mismo id y no ha confirmado, espera a que termine.
        """
