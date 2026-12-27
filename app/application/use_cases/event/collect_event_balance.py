"""US-17: cobra el saldo pre-show con evidencia e inicia el evento de forma indivisible."""

import logging
from uuid import uuid4

from app.application.dtos.balance_collection_dto import (
    BalanceCollectionDTO,
    BalancePaymentDTO,
    CollectEventBalanceInput,
)
from app.application.dtos.event_schedule_dto import ScheduleActor
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.crew_schedule_read_port import ICrewScheduleReadPort
from app.application.ports.output.event_repository_port import IEventRepositoryPort
from app.application.ports.output.payment_evidence_storage_port import IPaymentEvidenceStoragePort
from app.application.ports.output.pre_show_payment_verification_port import (
    IPreShowPaymentVerificationPort,
)
from app.application.use_cases.event.event_operation_access import authorize_event
from app.domain.entities.balance_collection import validate_balance_terms
from app.domain.entities.payment import (
    Payment,
    PaymentAuditStatus,
    PaymentConcept,
    PaymentValidationStatus,
)
from app.domain.exceptions.resource_exceptions import ResourceNotFoundError
from app.domain.exceptions.storage_exceptions import EvidenceValidationError

logger = logging.getLogger(__name__)


class CollectEventBalanceUseCase:
    def __init__(
        self,
        events: IEventRepositoryPort,
        payments: IPreShowPaymentVerificationPort,
        storage: IPaymentEvidenceStoragePort,
        crews: ICrewScheduleReadPort,
        clock: IClockPort,
    ) -> None:
        self._events, self._payments, self._storage = events, payments, storage
        self._crews, self._clock = crews, clock

    async def execute(
        self, dto: CollectEventBalanceInput, actor: ScheduleActor
    ) -> BalanceCollectionDTO:
        await authorize_event(dto.event_id, actor, self._crews)
        amount = validate_balance_terms(dto.amount, dto.payment_method, dto.transaction_reference)
        if not dto.evidence_data or len(dto.evidence_data) > self._storage.max_bytes():
            raise EvidenceValidationError("La evidencia es obligatoria y no puede superar 5 MiB.")
        payment_id = uuid4()
        path = await self._storage.store(
            data=dto.evidence_data,
            content_type=dto.evidence_content_type,
            original_filename=dto.evidence_filename,
        )
        persist_attempted = False
        try:
            event = await self._events.get_by_id_for_update(dto.event_id)
            if event is None:
                raise ResourceNotFoundError("El evento no existe.")
            event.validate_start_state()
            # La suma se lee con la fila ya bloqueada, en la misma sesión.
            verified = await self._payments.get_verified_balance_total(event.id)
            started_at = self._clock.utcnow()
            event.collect_balance_and_start(
                verified_balance_amount=verified,
                collected_amount=amount,
                started_at=started_at,
            )
            payment = Payment(
                id=payment_id,
                quote_id=event.quote_id,
                event_id=event.id,
                concept=PaymentConcept.BALANCE,
                payment_method=dto.payment_method,
                amount=amount,
                evidence_path=path,
                transaction_reference=dto.transaction_reference,
                validation_status=PaymentValidationStatus.VERIFIED,
                audit_status=PaymentAuditStatus.UNREVIEWED,
                registered_by_user_id=actor.user_id,
                created_at=started_at,
            )
            persist_attempted = True
            await self._events.save_balance_collection(event, payment)
        except BaseException:
            rolled_back = False
            try:
                await self._events.rollback_operation()
                rolled_back = True
            except Exception:
                logger.exception("No se pudo confirmar el rollback del cobro de saldo.")
            try:
                # La comprobación del repositorio es por ID de pago, válida para cualquier cobro.
                if not persist_attempted or (
                    rolled_back and await self._events.can_discard_extension_evidence(payment_id)
                ):
                    await self._storage.delete(path)
                else:
                    logger.warning(
                        "Se conserva la evidencia: el pago está persistido o su commit es incierto."
                    )
            except Exception:
                logger.exception("No se pudo eliminar la evidencia de un cobro fallido.")
            raise
        assert event.actual_start_time is not None
        return BalanceCollectionDTO(
            event.id,
            event.status,
            event.actual_start_time,
            BalancePaymentDTO(
                payment.id,
                PaymentConcept.BALANCE,
                payment.amount.amount,
                PaymentValidationStatus.VERIFIED,
                PaymentAuditStatus.UNREVIEWED,
            ),
        )
