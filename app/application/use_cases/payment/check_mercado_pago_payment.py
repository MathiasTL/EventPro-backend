"""Comprobación "ya pagué": busca el pago en Mercado Pago y lo procesa (spec 10, 4.2 y 4.8).

Busca los pagos con ``external_reference`` igual al id de la cotización y procesa cada uno
aprobado con ``ProcessMercadoPagoPayment``, el mismo caso de uso del webhook: es idempotente,
así que una notificación simultánea no duplica nada. Un pago aprobado dentro de la vigencia del
link se acepta aunque la cotización ya haya vencido (4.8); solo si no hay pago se informa que la
cotización venció, para preparar una nueva (4.7).

El procesamiento encola la respuesta al cliente en la transacción del pago; el resultado dice si
ya se encoló (``client_notified``) o si el pago ya estaba registrado (``repeated``), para que el
bot no repita el aviso.
"""

from uuid import UUID

from app.application.dtos.payment_link_dto import PaymentCheckResult, PaymentCheckStatus
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoUnitOfWork
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.application.ports.output.payment_notifier_port import IPaymentNotifierPort
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessOutcome,
    ProcessStatus,
)
from app.core.logging import get_logger
from app.domain.entities.payment import PaymentValidationStatus
from app.domain.entities.quote import QuoteStatus
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)

# Si hay varios pagos aprobados, la respuesta al cliente es la del más favorable.
_PRIORITY = (
    PaymentCheckStatus.APPROVED,
    PaymentCheckStatus.ALREADY_APPROVED,
    PaymentCheckStatus.CONFIRMING,
    PaymentCheckStatus.DUPLICATE,
)


class CheckMercadoPagoPayment:
    def __init__(
        self,
        gateway: IPaymentGatewayPort | None,
        process: ProcessMercadoPagoPayment,
        unit_of_work: MercadoPagoUnitOfWork,
        clock: IClockPort,
        notifier: IPaymentNotifierPort | None = None,
    ) -> None:
        self._gateway = gateway
        self._process = process
        self._unit_of_work = unit_of_work
        self._clock = clock
        # Los links anulados por este pago avisan a sus clientes por aquí.
        self._notifier = notifier

    async def execute(self, quote_id: UUID) -> PaymentCheckResult:
        log = get_logger("mercado_pago").bind(quote_id=str(quote_id))
        if self._gateway is None:
            return await self._not_found(quote_id, PaymentCheckStatus.NOT_FOUND)
        try:
            payments = await self._gateway.search_payments(str(quote_id))
        except (PaymentGatewayUnavailableError, PaymentGatewayRejectedError) as error:
            log.warning("mercado_pago_payment_search_failed", error_type=type(error).__name__)
            return await self._not_found(quote_id, PaymentCheckStatus.UNAVAILABLE)

        best: tuple[PaymentCheckStatus, ProcessOutcome] | None = None
        unavailable = False
        for payment in payments:
            if not payment.is_approved:
                continue
            outcome = await self._process.execute(payment.mp_payment_id)
            if self._notifier is not None and outcome.voided_quote_ids:
                await self._notifier.notify_voided_links(outcome.voided_quote_ids)
            status = _status_for(outcome)
            if status is PaymentCheckStatus.UNAVAILABLE:
                unavailable = True
            elif status is not None and (
                best is None or _PRIORITY.index(status) < _PRIORITY.index(best[0])
            ):
                best = (status, outcome)
        log.info("mercado_pago_payment_checked", found=best is not None)
        if best is not None:
            status, outcome = best
            return PaymentCheckResult(
                status,
                client_notified=outcome.client_notified,
                repeated=outcome.status is ProcessStatus.ALREADY_PROCESSED,
            )
        return await self._not_found(
            quote_id,
            PaymentCheckStatus.UNAVAILABLE if unavailable else PaymentCheckStatus.NOT_FOUND,
        )

    async def _not_found(self, quote_id: UUID, status: PaymentCheckStatus) -> PaymentCheckResult:
        now = self._clock.utcnow()
        async with self._unit_of_work() as tx:
            quote = await tx.quotes.get_by_id(quote_id)
        expired = quote is None or quote.is_terminal or now >= quote.expires_at
        if quote is not None and quote.status is QuoteStatus.CONVERTED:
            # Convertida por otro camino (por ejemplo, un Yape ya verificado): no es vencimiento.
            expired = False
        return PaymentCheckResult(status, quote_expired=expired)


def _status_for(outcome: ProcessOutcome) -> PaymentCheckStatus | None:
    if outcome.status is ProcessStatus.VERIFIED:
        return PaymentCheckStatus.APPROVED
    if outcome.status is ProcessStatus.MANUAL_REVIEW:
        return PaymentCheckStatus.CONFIRMING
    if outcome.status is ProcessStatus.DUPLICATE:
        return PaymentCheckStatus.DUPLICATE
    if outcome.status is ProcessStatus.GATEWAY_UNAVAILABLE:
        return PaymentCheckStatus.UNAVAILABLE
    if outcome.status is ProcessStatus.ALREADY_PROCESSED and outcome.payment_status is not None:
        return {
            PaymentValidationStatus.VERIFIED: PaymentCheckStatus.ALREADY_APPROVED,
            PaymentValidationStatus.REQUIRES_MANUAL_APPROVAL: PaymentCheckStatus.CONFIRMING,
            PaymentValidationStatus.PENDING_VERIFICATION: PaymentCheckStatus.CONFIRMING,
            PaymentValidationStatus.REFUND_PENDING: PaymentCheckStatus.DUPLICATE,
            PaymentValidationStatus.REFUNDED: PaymentCheckStatus.DUPLICATE,
        }.get(outcome.payment_status)
    return None
