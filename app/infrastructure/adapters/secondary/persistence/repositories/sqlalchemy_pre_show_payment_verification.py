"""Total BALANCE verificado de un evento, leído de la tabla payments."""

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.entities.payment import PaymentConcept, PaymentValidationStatus
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.persistence.models.payment_model import PaymentModel


class SqlAlchemyPreShowPaymentVerification:
    """Usa la sesión de la solicitud para leer bajo el bloqueo del evento.

    La auditoría posterior (``audit_status``) no altera ``validation_status``:
    un cobro marcado ``FLAGGED`` sigue contando.
    """

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_verified_balance_total(self, event_id: UUID) -> Money:
        total = await self._session.scalar(
            select(func.sum(PaymentModel.amount)).where(
                PaymentModel.event_id == event_id,
                PaymentModel.concept == PaymentConcept.BALANCE.value,
                PaymentModel.validation_status == PaymentValidationStatus.VERIFIED.value,
            )
        )
        return Money(total) if total is not None else Money.zero()
