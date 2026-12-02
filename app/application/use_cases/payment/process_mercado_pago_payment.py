"""Procesa un pago de Mercado Pago: registro idempotente, validación y evento (spec 10, 4.1 y 4.9).

Las tres entradas (notificación, consulta periódica y "ya pagué") llaman a este caso de uso con el
id del pago. El aviso nunca se cree: el pago se consulta en Mercado Pago, fuera de la transacción.
Luego, en una sola transacción:

a. Se ignoran los pagos no aprobados (no se registra nada).
b. Se bloquea la cotización con el candado global de disponibilidad (antes de insertar, porque el
   pago referencia la cotización y así dos procesos del mismo pago se serializan).
c. ``insert_if_absent``: si el ``mp_payment_id`` ya estaba registrado, termina sin cambios.
d. Monto, moneda y fecha de aprobación se comparan con el adelanto y la vigencia del link; ante
   cualquier diferencia el pago queda en revisión manual (``MISMATCH`` o ``LATE_APPROVAL``).
e. Si la cotización ya tiene un adelanto verificado o está ``CONVERTED``, es un duplicado y queda
   en ``REFUND_PENDING`` sin evento. Si un encargado verifica otro adelanto a la vez sin tomar el
   candado de la cotización (``event_id`` explícito), el índice único de adelantos verificados
   rechaza este; la transacción se repite una vez y el pago queda como duplicado.
f. Una cotización ``EXPIRED`` no se reabre (D4): el pago va a revisión manual.
g. Con cupo ``AVAILABLE`` el sistema verifica el pago y crea el evento; con sobrecupo o
   ``CONFLICT`` el pago queda en revisión manual con su motivo.

En esa misma transacción se encola en el outbox la respuesta al cliente ("Pago aprobado",
"estamos confirmando tu fecha" o el aviso de duplicado): si el trabajo se corta después del
commit, el mensaje ya está guardado. Solo la llamada que registra el pago lo encola; un
``ALREADY_PROCESSED`` no envía nada, así que el webhook, el cron y "ya pagué" no lo duplican.

Después de confirmar, se emite el contrato (``issue_for_event`` sin usuario), se anulan los links
que el evento nuevo deja sin cupo y se avisa al encargado (4.5) si el pago quedó en revisión,
es un duplicado o el contrato falló. Si el contrato falla, el pago sigue verificado.

Si el proceso se corta después del commit, esos pasos se retoman (punto 3 de la revisión del PR
#64): un ``ALREADY_PROCESSED`` de un pago ``VERIFIED`` cuyo evento aún no tiene contrato emitido
vuelve a ejecutar ``issue_for_event`` y la anulación de links (los dos son idempotentes), y la
consulta periódica hace lo mismo con ``resume`` para los pagos de las últimas 48 horas. El aviso
``CONTRACT_FAILED`` lleva una clave por pago, así que se publica una sola vez.
"""

from dataclasses import replace
from uuid import UUID

from app.application.dtos.payment_attention_dto import (
    PaymentAttention,
    PaymentAttentionReason,
    attention_for_review,
)
from app.application.dtos.payment_gateway_dto import GatewayPayment
from app.application.dtos.payment_process_dto import ProcessOutcome, ProcessStatus
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.mercado_pago_unit_of_work_port import (
    MercadoPagoTransaction,
    MercadoPagoUnitOfWork,
)
from app.application.ports.output.payment_attention_port import IPaymentAttentionPort
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.application.use_cases.bot import bot_messages as texts
from app.application.use_cases.payment.review_reasons import review_reason_for
from app.application.use_cases.payment.void_conflicting_payment_links import (
    VoidConflictingPaymentLinks,
)
from app.core.logging import get_logger
from app.domain.entities.payment import ManualReviewReason, Payment, PaymentValidationStatus
from app.domain.entities.quote import Quote, QuoteStatus
from app.domain.exceptions.payment_exceptions import AdvanceAlreadyVerifiedError
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.domain.value_objects.money import Money

AUDIT_ACTION = "MP_PAYMENT_VERIFIED"

# Lo que el cliente recibe en la transacción que registra el pago (spec 10, sección 5).
_CLIENT_TEXTS = {
    ProcessStatus.VERIFIED: texts.PAYMENT_APPROVED,
    ProcessStatus.MANUAL_REVIEW: texts.PAYMENT_CONFIRMING,
    ProcessStatus.DUPLICATE: texts.PAYMENT_DUPLICATE,
}


class ProcessMercadoPagoPayment:
    def __init__(
        self,
        gateway: IPaymentGatewayPort | None,
        unit_of_work: MercadoPagoUnitOfWork,
        clock: IClockPort,
        void_links: VoidConflictingPaymentLinks | None = None,
        attention: IPaymentAttentionPort | None = None,
    ) -> None:
        self._gateway = gateway
        self._unit_of_work = unit_of_work
        self._clock = clock
        self._void_links = void_links
        self._attention = attention

    async def execute(self, mp_payment_id: str) -> ProcessOutcome:
        log = get_logger("mercado_pago").bind(mp_payment_id=mp_payment_id)
        if self._gateway is None:
            return ProcessOutcome(ProcessStatus.GATEWAY_DISABLED, mp_payment_id)
        try:
            remote = await self._gateway.get_payment(mp_payment_id)
        except PaymentGatewayUnavailableError:
            log.warning("mercado_pago_payment_lookup_failed")
            return ProcessOutcome(ProcessStatus.GATEWAY_UNAVAILABLE, mp_payment_id)
        except PaymentGatewayRejectedError:
            log.warning("mercado_pago_payment_lookup_rejected")
            return ProcessOutcome(ProcessStatus.NOT_FOUND, mp_payment_id)
        if remote is None:
            log.warning("mercado_pago_payment_not_found")
            return ProcessOutcome(ProcessStatus.NOT_FOUND, mp_payment_id)
        mp_payment_id = remote.mp_payment_id
        if not remote.is_approved:
            log.info("mercado_pago_payment_not_approved", status=remote.status)
            return ProcessOutcome(ProcessStatus.NOT_APPROVED, mp_payment_id)
        quote_id = _quote_id(remote.external_reference)
        if quote_id is None:
            log.warning("mercado_pago_payment_unknown_reference")
            return ProcessOutcome(ProcessStatus.UNKNOWN_REFERENCE, mp_payment_id)
        if remote.currency != "PEN" or remote.amount <= 0:
            # El pago no se puede registrar como adelanto (solo PEN y positivo); lo revisa el
            # encargado en Mercado Pago. Registrarlo con otra moneda falsearía el monto.
            log.error(
                "mercado_pago_payment_unrecordable",
                quote_id=str(quote_id),
                currency=remote.currency,
            )
            outcome = ProcessOutcome(
                ProcessStatus.MANUAL_REVIEW,
                mp_payment_id,
                quote_id=quote_id,
                review_reason=ManualReviewReason.MISMATCH,
            )
            # Nada quedó registrado y la consulta periódica lo verá de nuevo: un solo aviso.
            await self._notify_manager(outcome, dedup_key=f"mp:{mp_payment_id}")
            return outcome

        outcome = await self._record(remote, quote_id)
        log.info(
            "mercado_pago_payment_processed",
            quote_id=str(quote_id),
            outcome=outcome.status,
            review_reason=outcome.review_reason,
        )
        if outcome.status is ProcessStatus.ALREADY_PROCESSED:
            return await self._resume_if_pending(outcome)
        if outcome.status is not ProcessStatus.VERIFIED or outcome.event_id is None:
            await self._notify_manager(outcome)
            return outcome
        return await self._complete(outcome, quote_id)

    async def resume(self, payment: Payment) -> ProcessOutcome:
        """Retoma el contrato y la anulación de un pago ya verificado (consulta periódica)."""

        get_logger("mercado_pago").info(
            "mercado_pago_payment_resumed",
            mp_payment_id=payment.mp_payment_id,
            quote_id=str(payment.quote_id),
        )
        return await self._complete(
            _outcome(ProcessStatus.ALREADY_PROCESSED, payment), payment.quote_id
        )

    async def _resume_if_pending(self, outcome: ProcessOutcome) -> ProcessOutcome:
        """Un pago verificado cuyo proceso se cortó tras el commit: faltan contrato y anulación."""

        if (
            outcome.payment_status is not PaymentValidationStatus.VERIFIED
            or outcome.event_id is None
            or outcome.quote_id is None
        ):
            return outcome
        async with self._unit_of_work() as tx:
            pending = await tx.payments.lacks_contract(outcome.event_id)
        if not pending:
            return outcome
        get_logger("mercado_pago").info(
            "mercado_pago_payment_resumed",
            mp_payment_id=outcome.mp_payment_id,
            quote_id=str(outcome.quote_id),
        )
        return await self._complete(outcome, outcome.quote_id)

    async def _complete(self, outcome: ProcessOutcome, quote_id: UUID) -> ProcessOutcome:
        """Pasos posteriores al commit de un pago verificado: contrato, links y aviso."""

        assert outcome.event_id is not None
        contract_issued = await self._issue_contract(outcome.event_id, quote_id)
        voided = await self._void_links.execute(quote_id) if self._void_links else ()
        outcome = replace(outcome, contract_issued=contract_issued, voided_quote_ids=voided)
        if outcome.status is ProcessStatus.VERIFIED or not contract_issued:
            await self._notify_manager(outcome)
        return outcome

    async def _record(self, remote: GatewayPayment, quote_id: UUID) -> ProcessOutcome:
        try:
            return await self._record_once(remote, quote_id)
        except AdvanceAlreadyVerifiedError:
            # Otro adelanto ganó la verificación: al repetir, (e) lo ve y marca el duplicado.
            get_logger("mercado_pago").info(
                "mercado_pago_payment_lost_verification_race",
                mp_payment_id=remote.mp_payment_id,
                quote_id=str(quote_id),
            )
            return await self._record_once(remote, quote_id)

    async def _record_once(self, remote: GatewayPayment, quote_id: UUID) -> ProcessOutcome:
        async with self._unit_of_work() as tx:
            outcome = await self._register(tx, remote, quote_id)
            return await _tell_client(tx, outcome)

    async def _register(
        self, tx: MercadoPagoTransaction, remote: GatewayPayment, quote_id: UUID
    ) -> ProcessOutcome:
        now = self._clock.utcnow()
        quote = await tx.quote_store.lock_quote(quote_id)
        if quote is None:
            return ProcessOutcome(ProcessStatus.UNKNOWN_REFERENCE, remote.mp_payment_id)
        payment = Payment.from_mercado_pago(
            quote_id=quote_id,
            amount=Money(remote.amount),
            mp_payment_id=remote.mp_payment_id,
            # Un pago aprobado siempre trae la fecha; si faltara, se revisa a mano.
            mp_date_approved=remote.date_approved or now,
        )
        if not await tx.payments.insert_if_absent(payment):
            return await self._already_processed(tx, remote.mp_payment_id, quote_id)

        reason = await self._mismatch(tx, remote, quote)
        if reason is not None:
            return await self._review(tx, payment, reason)
        if quote.status is QuoteStatus.CONVERTED or (
            await tx.payments.find_verified_advance(quote_id) is not None
        ):
            payment.mark_duplicate()
            await tx.payments.save(payment)
            return _outcome(ProcessStatus.DUPLICATE, payment)
        if quote.status is QuoteStatus.EXPIRED:
            return await self._review(tx, payment, ManualReviewReason.LATE_APPROVAL)
        if quote.status is not QuoteStatus.PAYMENT_STARTED:
            return await self._review(tx, payment, ManualReviewReason.MISMATCH)

        created = await tx.quote_events.ensure_event(quote_id)
        if created.event_id is None:
            return await self._review(tx, payment, review_reason_for(created.availability))
        payment.verify_by_system(event_id=created.event_id, verified_at=now)
        await tx.contracts.prepare_payment_event(created.event_id, quote_id)
        await tx.payments.save(payment)
        await tx.audit.record(
            action=AUDIT_ACTION,
            entity_name="payments",
            entity_id=payment.id,
            user_id=None,
            old_values={"validation_status": PaymentValidationStatus.PENDING_VERIFICATION.value},
            new_values={
                "validation_status": payment.validation_status.value,
                "event_id": str(created.event_id),
                "mp_payment_id": remote.mp_payment_id,
            },
        )
        return _outcome(ProcessStatus.VERIFIED, payment)

    @staticmethod
    async def _mismatch(
        tx: MercadoPagoTransaction, remote: GatewayPayment, quote: Quote
    ) -> ManualReviewReason | None:
        # La moneda ya se validó (PEN); el monto se compara sin redondear.
        if remote.amount != quote.liquidation.advance_amount.amount:
            return ManualReviewReason.MISMATCH
        link = await tx.payment_links.get_by_quote_id(quote.id)
        if link is None or remote.date_approved is None:
            return ManualReviewReason.MISMATCH
        if not link.accepts_approval_at(remote.date_approved):
            return ManualReviewReason.LATE_APPROVAL
        return None

    @staticmethod
    async def _review(
        tx: MercadoPagoTransaction, payment: Payment, reason: ManualReviewReason
    ) -> ProcessOutcome:
        payment.require_manual_approval(reason)
        await tx.payments.save(payment)
        return _outcome(ProcessStatus.MANUAL_REVIEW, payment)

    @staticmethod
    async def _already_processed(
        tx: MercadoPagoTransaction, mp_payment_id: str, quote_id: UUID
    ) -> ProcessOutcome:
        existing = await tx.payments.get_by_mp_payment_id(mp_payment_id)
        if existing is None:  # pragma: no cover - el índice único garantiza que existe.
            return ProcessOutcome(ProcessStatus.ALREADY_PROCESSED, mp_payment_id, quote_id)
        return _outcome(ProcessStatus.ALREADY_PROCESSED, existing)

    async def _issue_contract(self, event_id: UUID, quote_id: UUID) -> bool:
        try:
            async with self._unit_of_work() as tx:
                await tx.contracts.issue_for_event(event_id, None)
        except Exception as exc:  # noqa: BLE001 - el pago ya está confirmado y verificado.
            get_logger("mercado_pago").error(
                "mercado_pago_contract_failed",
                quote_id=str(quote_id),
                event_id=str(event_id),
                error_type=type(exc).__name__,
            )
            return False
        return True

    async def _notify_manager(
        self, outcome: ProcessOutcome, *, dedup_key: str | None = None
    ) -> None:
        """Aviso al encargado (4.5) por lo que este procesamiento registró; nunca lanza."""

        if self._attention is None:
            return
        if outcome.status is ProcessStatus.MANUAL_REVIEW:
            reason = attention_for_review(outcome.review_reason)
        elif outcome.status is ProcessStatus.DUPLICATE:
            reason = PaymentAttentionReason.DUPLICATE
        elif (
            outcome.payment_status is PaymentValidationStatus.VERIFIED
            and outcome.event_id is not None
            and not outcome.contract_issued
        ):
            reason = PaymentAttentionReason.CONTRACT_FAILED
            # Primer intento y reintentos (cron, webhook) avisan una sola vez por pago.
            dedup_key = f"contract:{outcome.payment_id}"
        else:
            return
        await self._attention.notify(
            PaymentAttention(
                reason=reason,
                quote_id=outcome.quote_id,
                payment_id=outcome.payment_id,
                conversation_id=outcome.conversation_id,
                dedup_key=dedup_key,
            )
        )


async def _tell_client(tx: MercadoPagoTransaction, outcome: ProcessOutcome) -> ProcessOutcome:
    """Encola la respuesta al cliente con el pago recién registrado (misma transacción)."""

    text = _CLIENT_TEXTS.get(outcome.status)
    if text is None or tx.client_messages is None or outcome.quote_id is None:
        return outcome
    conversation_id = await tx.client_messages.send(outcome.quote_id, text)
    if conversation_id is None:
        return outcome
    return replace(outcome, client_notified=True, conversation_id=conversation_id)


def _outcome(status: ProcessStatus, payment: Payment) -> ProcessOutcome:
    assert payment.mp_payment_id is not None
    return ProcessOutcome(
        status=status,
        mp_payment_id=payment.mp_payment_id,
        quote_id=payment.quote_id,
        payment_id=payment.id,
        payment_status=payment.validation_status,
        event_id=payment.event_id,
        review_reason=payment.manual_review_reason,
    )


def _quote_id(reference: str | None) -> UUID | None:
    if reference is None:
        return None
    try:
        return UUID(reference)
    except ValueError:
        return None


__all__ = ["ProcessMercadoPagoPayment", "ProcessOutcome", "ProcessStatus"]
