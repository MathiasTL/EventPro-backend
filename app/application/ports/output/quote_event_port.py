"""Puertos para crear el evento de una cotización conversacional al verificar su adelanto."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.catalog_dto import InventoryRequirementDTO
from app.domain.entities.quote import Quote
from app.domain.value_objects.time_window import TimeWindow


class IQuoteEventStore(Protocol):
    """Persistencia transaccional; nunca confirma, la transacción es del llamador."""

    async def lock_quote(self, quote_id: UUID) -> Quote | None:
        """Toma el candado global de disponibilidad y bloquea la cotización."""

    async def existing_event(self, quote_id: UUID) -> tuple[UUID, str] | None:
        """Devuelve ``(event_id, status)`` del evento de la cotización, si existe."""

    async def add_event(
        self,
        quote: Quote,
        event_id: UUID,
        window: TimeWindow,
        requirements: tuple[InventoryRequirementDTO, ...],
    ) -> None:
        """Inserta el evento ``AWAITING_SIGNATURE`` con sus reservas de inventario."""

    async def save_quote(self, quote: Quote) -> None: ...


# Por defecto solo se crea el evento si el horario está libre.
ONLY_AVAILABLE = frozenset({AvailabilityStatus.AVAILABLE})
ANY_AVAILABILITY = frozenset(AvailabilityStatus)


@dataclass(frozen=True)
class QuoteEventResult:
    """Evento de la cotización (``None`` si no se creó) y el cupo evaluado para crearlo.

    ``availability`` es ``None`` cuando no se evaluó: el evento ya existía o se pidió
    ``check_availability=False`` (sobrecupo autorizado).
    """

    event_id: UUID | None
    availability: AvailabilityStatus | None


class IQuoteEventProvisioner(Protocol):
    async def ensure_event(
        self,
        quote_id: UUID,
        *,
        check_availability: bool = True,
        accept: frozenset[AvailabilityStatus] = ONLY_AVAILABLE,
    ) -> QuoteEventResult:
        """Devuelve el evento de la cotización, creándolo si falta.

        Con ``check_availability=False`` (sobrecupo autorizado) no se valida el cupo. Si se valida
        y el estado no está en ``accept``, no se crea nada y ``event_id`` es ``None``.
        """
