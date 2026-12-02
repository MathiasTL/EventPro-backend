"""Consulta periódica de pagos de los links vigentes (spec 10, 4.2 y 4.8).

Respaldo de las notificaciones (que en modo de prueba no llegan): recorre los links con
``expires_at + margen > ahora`` cuya cotización espera el pago (o venció dentro del margen),
también los ``VOIDED``: Mercado Pago puede cobrar antes de aplicar el vencimiento de la
preferencia anulada, y ese pago queda en revisión (``CONFLICT``) si el horario ya no está. Los
recorre, busca en Mercado Pago por ``external_reference`` y procesa cada pago aprobado con
``ProcessMercadoPagoPayment``, el mismo caso de uso del webhook y de "ya pagué". Cada pago se
procesa en sus propias transacciones y un error en una cotización no corta el lote. Al cliente
le responde el notificador, solo si este procesamiento registró el pago.

Un ciclo recorre todos los links en páginas de ``batch_size`` hasta agotarlos o agotar su tiempo
(``time_budget``, menor que el tope del trabajo en el worker). Cada link consultado guarda
``last_polled_at`` y la lista empieza por los nunca consultados y luego por la consulta más
antigua: si el tiempo no alcanza, el ciclo siguiente continúa donde quedó (punto 2 de la revisión
del PR #64). Un link que falla también queda marcado, para que no bloquee a los demás.

Cada ciclo también recupera los pagos ``MERCADO_PAGO`` verificados en las últimas 48 horas cuyo
evento aún no tiene contrato emitido: el proceso que los verificó se cortó después del commit y
nadie volvió a llamar (punto 3 de la revisión del PR #64). ``ProcessMercadoPagoPayment.resume``
emite el contrato y anula los links; los dos pasos son idempotentes.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from uuid import UUID

from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoUnitOfWork
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.application.ports.output.payment_notifier_port import IPaymentNotifierPort
from app.application.use_cases.payment.process_mercado_pago_payment import (
    ProcessMercadoPagoPayment,
    ProcessStatus,
)
from app.core.logging import get_logger
from app.domain.entities.payment_link import PaymentLink

# Tamaño de cada página de links. Un ciclo recorre todas las páginas que le permita su tiempo; si
# Mercado Pago está lento, el cerrojo del worker salta los ciclos siguientes hasta que este termine.
DEFAULT_BATCH_SIZE = 50
# Tiempo de un ciclo; el worker lo corta a los 300 s (POLL_TIMEOUT_SECONDS) y esto deja margen
# para terminar el link en curso (hasta tres llamadas de 6 s a Mercado Pago) y la base de datos.
DEFAULT_TIME_BUDGET = timedelta(seconds=240)
# Ventana de recuperación de pagos verificados sin contrato (proceso cortado tras el commit).
RECOVERY_WINDOW = timedelta(hours=48)


@dataclass(frozen=True)
class PollSummary:
    checked: int = 0
    processed: int = 0
    failed: int = 0
    # El tiempo del ciclo se agotó con links por consultar: el siguiente continúa donde quedó.
    pending: bool = False
    # Pagos verificados a los que se les retomó el contrato y la anulación de links.
    recovered: int = 0


class PollMercadoPagoPayments:
    def __init__(
        self,
        gateway: IPaymentGatewayPort | None,
        unit_of_work: MercadoPagoUnitOfWork,
        process: ProcessMercadoPagoPayment,
        clock: IClockPort,
        *,
        grace: timedelta,
        notifier: IPaymentNotifierPort | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        time_budget: timedelta = DEFAULT_TIME_BUDGET,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if batch_size <= 0:
            raise ValueError("batch_size debe ser mayor que cero")
        if time_budget <= timedelta(0):
            raise ValueError("time_budget debe ser mayor que cero")
        self._gateway = gateway
        self._unit_of_work = unit_of_work
        self._process = process
        self._clock = clock
        self._grace = grace
        self._notifier = notifier
        self._batch_size = batch_size
        self._time_budget = time_budget.total_seconds()
        self._monotonic = monotonic

    async def execute(self) -> PollSummary:
        gateway = self._gateway
        if gateway is None:
            # Mercado Pago desactivado: el cron no hace nada (tampoco hay pagos nuevos que retomar).
            return PollSummary()
        deadline = self._monotonic() + self._time_budget
        recovered = await self._recover_contracts()
        log = get_logger("mercado_pago")
        seen: set[UUID] = set()
        processed = failed = 0
        pending = False
        while True:
            if self._monotonic() >= deadline:
                pending = True
                break
            async with self._unit_of_work() as tx:
                page = await tx.payment_links.list_pollable(
                    now=self._clock.utcnow(),
                    grace=self._grace,
                    limit=self._batch_size,
                    exclude=seen,
                )
            if not page:
                break
            for link in page:
                if self._monotonic() >= deadline:
                    pending = True
                    break
                seen.add(link.id)
                found, ok = await self._poll_link(gateway, link)
                processed += found
                failed += 0 if ok else 1
            if pending:
                break
        summary = PollSummary(
            checked=len(seen),
            processed=processed,
            failed=failed,
            recovered=recovered,
            pending=pending,
        )
        if seen or recovered:
            log.info("mercado_pago_poll_done", **summary.__dict__)
        if pending:
            log.warning("mercado_pago_poll_time_budget_exhausted", checked=len(seen))
        return summary

    async def _poll_link(self, gateway: IPaymentGatewayPort, link: PaymentLink) -> tuple[int, bool]:
        """Consulta y procesa los pagos de un link; luego lo marca consultado. Nunca lanza."""

        log = get_logger("mercado_pago")
        processed, ok = 0, True
        try:
            payments = await gateway.search_payments(str(link.quote_id))
            for payment in payments:
                if not payment.is_approved:
                    continue
                outcome = await self._process.execute(payment.mp_payment_id)
                if outcome.status is ProcessStatus.GATEWAY_UNAVAILABLE:
                    raise RuntimeError("Mercado Pago no respondió al consultar el pago")
                if self._notifier is not None:
                    await self._notifier.notify_outcome(outcome)
                processed += 1
        except Exception as error:  # noqa: BLE001 - una cotización no corta el lote.
            ok = False
            log.warning(
                "mercado_pago_poll_failed",
                quote_id=str(link.quote_id),
                error_type=type(error).__name__,
            )
        try:
            # También si falló: pasa al final de la cola y no bloquea a los demás.
            async with self._unit_of_work() as tx:
                await tx.payment_links.mark_polled(link.id, self._clock.utcnow())
        except Exception as error:  # noqa: BLE001 - el ciclo sigue; se reintentará.
            log.warning(
                "mercado_pago_poll_mark_failed",
                quote_id=str(link.quote_id),
                error_type=type(error).__name__,
            )
        return processed, ok

    async def _recover_contracts(self) -> int:
        """Pagos verificados sin contrato (proceso cortado tras el commit); nunca lanza."""

        log = get_logger("mercado_pago")
        try:
            async with self._unit_of_work() as tx:
                pending = await tx.payments.list_verified_mercado_pago_without_contract(
                    since=self._clock.utcnow() - RECOVERY_WINDOW, limit=self._batch_size
                )
        except Exception as error:  # noqa: BLE001 - la consulta de pagos sigue igual.
            log.warning("mercado_pago_recovery_failed", error_type=type(error).__name__)
            return 0
        recovered = 0
        for payment in pending:
            try:
                outcome = await self._process.resume(payment)
                if self._notifier is not None and outcome.voided_quote_ids:
                    await self._notifier.notify_voided_links(outcome.voided_quote_ids)
                recovered += 1
            except Exception as error:  # noqa: BLE001 - un pago no corta el lote.
                log.warning(
                    "mercado_pago_recovery_failed",
                    quote_id=str(payment.quote_id),
                    error_type=type(error).__name__,
                )
        return recovered
