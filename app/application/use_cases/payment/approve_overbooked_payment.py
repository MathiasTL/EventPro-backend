"""RF-20 / US-10: resolución manual de un pago en ``REQUIRES_MANUAL_APPROVAL``.

El encargado aprueba el sobrecupo (el pago pasa a ``VERIFIED``) o lo rechaza (el pago
pasa a ``REFUND_PENDING`` y luego a ``REFUNDED``). La aprobación es un **estado del
pago**, no del evento (RN-04). Cada decisión se registra en la bitácora.

Decisión C6 (spec 10): un adelanto que quedó en revisión por ``CONFLICT`` (o cuyo cupo nunca se
evaluó: ``MISMATCH`` y ``LATE_APPROVAL``) revalida el cupo bajo el candado de disponibilidad al
aprobarse. Si sigue en ``CONFLICT`` se rechaza con ``SlotStillInConflictError``, salvo que el
encargado envíe ``resolution_note`` con la solución acordada con el cliente, que queda en la
auditoría. El sobrecupo (``OVERBOOKED`` o sin motivo) se aprueba como siempre, sin revalidar.

Ninguna aprobación deja dos adelantos ``VERIFIED`` en la cotización: si ya hay otro, falla con
``AdvanceAlreadyVerifiedError`` (409) y el encargado rechaza este pago (``REFUND_PENDING``).
"""

from __future__ import annotations

from datetime import UTC, datetime

from app.application.dtos.availability_dto import AvailabilityStatus
from app.application.dtos.override_dto import (
    ApproveOverbookedDTO,
    ApproveOverbookedInput,
    OverbookedDecision,
)
from app.application.ports.output.contract_port import IContractIssuer
from app.application.ports.output.event_repository_port import IEventRepositoryPort
from app.application.ports.output.payment_repository_port import IPaymentRepositoryPort
from app.application.ports.output.quote_event_port import (
    ANY_AVAILABILITY,
    IQuoteEventProvisioner,
    QuoteEventResult,
)
from app.application.services.audit_service import AuditService
from app.application.use_cases.payment.single_verified_advance import (
    ensure_no_other_verified_advance,
)
from app.domain.entities.payment import ManualReviewReason, Payment, PaymentValidationStatus
from app.domain.exceptions.payment_exceptions import (
    InvalidPaymentStateError,
    SlotStillInConflictError,
)
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError, ValidationError

# Motivos cuyo cupo hay que (re)validar al aprobar.
_REVALIDATED_REASONS = frozenset(
    {ManualReviewReason.CONFLICT, ManualReviewReason.MISMATCH, ManualReviewReason.LATE_APPROVAL}
)
# Sin resolution_note se aprueba el sobrecupo, pero no un horario ocupado.
_ACCEPTED_WITHOUT_NOTE = frozenset(
    {AvailabilityStatus.AVAILABLE, AvailabilityStatus.REQUIRES_MANUAL_APPROVAL}
)


class ApproveOverbookedPaymentUseCase:
    """Aprueba o rechaza el sobrecupo de un adelanto."""

    def __init__(
        self,
        payments: IPaymentRepositoryPort,
        audit: AuditService,
        events: IEventRepositoryPort,
        contracts: IContractIssuer | None = None,
        quote_events: IQuoteEventProvisioner | None = None,
    ) -> None:
        self._payments = payments
        self._audit = audit
        self._events = events
        self._contracts = contracts
        self._quote_events = quote_events

    async def execute(self, dto: ApproveOverbookedInput) -> ApproveOverbookedDTO:
        payment = await self._payments.get_by_id(dto.payment_id)
        if payment is None:
            raise ResourceNotFoundError("Pago no encontrado")

        previous_status = payment.validation_status.value
        now = datetime.now(UTC)
        resolution_note = (dto.resolution_note or "").strip() or None
        rechecked: AvailabilityStatus | None = None

        if dto.decision is OverbookedDecision.APPROVE:
            event_id = dto.event_id
            if event_id is None:
                if self._quote_events is None or self._contracts is None:
                    raise ValidationError("event_id es obligatorio para aprobar el sobrecupo")
                if (
                    payment.validation_status
                    is not PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL
                ):
                    raise InvalidPaymentStateError("El pago no requiere aprobación manual.")
                created = await self._ensure_event(
                    self._quote_events, payment, resolution_note=resolution_note
                )
                rechecked = created.availability
                event_id = created.event_id
                assert event_id is not None
            elif await self._events.get_by_id_for_update(event_id) is None:
                raise ResourceNotFoundError("Evento no encontrado")
            # Después de _ensure_event, que toma el candado de la cotización.
            await ensure_no_other_verified_advance(self._payments, payment)
            if self._contracts is not None:
                await self._contracts.prepare_payment_event(event_id, payment.quote_id)
            payment.approve_overbooked(
                verified_by_user_id=dto.decided_by_user_id,
                event_id=event_id,
                approved_at=now,
            )
            action = "APPROVE_OVERBOOKED_PAYMENT"
        else:
            payment.mark_refund_pending()
            action = "REJECT_OVERBOOKED_PAYMENT"

        await self._payments.save(payment)
        if (
            dto.decision is OverbookedDecision.APPROVE
            and self._contracts is not None
            and payment.event_id is not None
        ):
            await self._contracts.issue_for_event(payment.event_id, dto.decided_by_user_id)
        await self._audit.record(
            action=action,
            entity_name="payments",
            entity_id=payment.id,
            user_id=dto.decided_by_user_id,
            old_values={"validation_status": previous_status},
            new_values=self._audit_values(
                payment, dto.notes, rechecked=rechecked, resolution_note=resolution_note
            ),
        )

        return ApproveOverbookedDTO(
            payment_id=payment.id,
            validation_status=payment.validation_status,
            event_created_id=payment.event_id
            if dto.decision is OverbookedDecision.APPROVE
            else None,
        )

    @staticmethod
    async def _ensure_event(
        quote_events: IQuoteEventProvisioner, payment: Payment, *, resolution_note: str | None
    ) -> QuoteEventResult:
        if payment.manual_review_reason not in _REVALIDATED_REASONS:
            # La aprobación es el sobrecupo autorizado: no se revalida el cupo.
            return await quote_events.ensure_event(payment.quote_id, check_availability=False)
        accept = ANY_AVAILABILITY if resolution_note else _ACCEPTED_WITHOUT_NOTE
        created = await quote_events.ensure_event(payment.quote_id, accept=accept)
        if created.event_id is None:
            raise SlotStillInConflictError(
                "El horario sigue en conflicto con otro evento. Para aprobar igual, indica en "
                "resolution_note la solución acordada con el cliente."
            )
        return created

    @staticmethod
    def _audit_values(
        payment: Payment,
        notes: str | None,
        *,
        rechecked: AvailabilityStatus | None,
        resolution_note: str | None,
    ) -> dict[str, object]:
        values: dict[str, object] = {
            "validation_status": payment.validation_status.value,
            "notes": notes,
        }
        if payment.manual_review_reason is not None:
            values["manual_review_reason"] = payment.manual_review_reason.value
        if rechecked is not None:
            values["availability_rechecked"] = rechecked.value
        if resolution_note is not None:
            values["resolution_note"] = resolution_note
        return values
