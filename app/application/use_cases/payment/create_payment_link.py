"""Crea el link de pago del adelanto con Mercado Pago Checkout Pro (spec 10, 4.1 y D3).

La vigencia es la menor entre el vencimiento de la cotización y 24 horas antes del evento; con
menos de la vigencia mínima no se crea link. Nunca lanza: si no hay link, el resultado dice por
qué y quien llama ofrece el camino manual (Yape o transferencia). La llamada a Mercado Pago queda
fuera de la transacción, que solo guarda el link y pasa la cotización a ``PAYMENT_STARTED``.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from uuid import UUID

from app.application.dtos.payment_gateway_dto import PaymentPreferenceRequest
from app.application.ports.output.clock_port import IClockPort
from app.application.ports.output.mercado_pago_unit_of_work_port import MercadoPagoUnitOfWork
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.core.logging import get_logger
from app.domain.entities.payment_link import MIN_LINK_VALIDITY, PaymentLink, payment_link_expiry
from app.domain.entities.quote import Quote
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)


class NoLinkReason(StrEnum):
    GATEWAY_DISABLED = "GATEWAY_DISABLED"
    GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"
    GATEWAY_REJECTED = "GATEWAY_REJECTED"
    VALIDITY_TOO_SHORT = "VALIDITY_TOO_SHORT"
    QUOTE_NOT_FOUND = "QUOTE_NOT_FOUND"
    QUOTE_NOT_OPEN = "QUOTE_NOT_OPEN"
    # La cotización ya tuvo un link que se anuló o venció; no se crea otro (D4).
    LINK_CLOSED = "LINK_CLOSED"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"


@dataclass(frozen=True)
class PaymentLinkResult:
    link: PaymentLink | None
    reason: NoLinkReason | None = None

    @property
    def created(self) -> bool:
        return self.link is not None


class CreatePaymentLink:
    def __init__(
        self,
        gateway: IPaymentGatewayPort | None,
        unit_of_work: MercadoPagoUnitOfWork,
        clock: IClockPort,
        *,
        min_validity: timedelta = MIN_LINK_VALIDITY,
    ) -> None:
        self._gateway = gateway
        self._unit_of_work = unit_of_work
        self._clock = clock
        self._min_validity = min_validity

    async def execute(self, quote_id: UUID) -> PaymentLinkResult:
        log = get_logger("mercado_pago")
        try:
            result = await self._create(quote_id)
        except Exception as exc:  # noqa: BLE001 - el resumen de la cotización no debe caerse.
            log.error("payment_link_failed", quote_id=str(quote_id), error_type=type(exc).__name__)
            return PaymentLinkResult(None, NoLinkReason.UNEXPECTED_ERROR)
        if result.link is None:
            log.info("payment_link_not_created", quote_id=str(quote_id), reason=result.reason)
        return result

    async def _create(self, quote_id: UUID) -> PaymentLinkResult:
        gateway = self._gateway
        if gateway is None:
            return PaymentLinkResult(None, NoLinkReason.GATEWAY_DISABLED)
        now = self._clock.utcnow()
        async with self._unit_of_work() as tx:
            existing = await tx.payment_links.get_by_quote_id(quote_id)
            quote = await tx.quotes.get_by_id(quote_id)
        if existing is not None:
            return self._existing(existing, now)
        if quote is None:
            return PaymentLinkResult(None, NoLinkReason.QUOTE_NOT_FOUND)
        if quote.is_terminal:
            return PaymentLinkResult(None, NoLinkReason.QUOTE_NOT_OPEN)
        expires_at = payment_link_expiry(
            quote_expires_at=quote.expires_at,
            event_date=quote.event_date,
            event_time=quote.event_time,
            now=now,
            min_validity=self._min_validity,
        )
        if expires_at is None:
            return PaymentLinkResult(None, NoLinkReason.VALIDITY_TOO_SHORT)

        log = get_logger("mercado_pago")
        try:
            preference = await gateway.create_preference(
                PaymentPreferenceRequest(
                    quote_id=quote.id,
                    amount=quote.liquidation.advance_amount,
                    description=_description(quote),
                    expires_at=expires_at,
                )
            )
        except PaymentGatewayUnavailableError:
            log.warning("payment_link_gateway_unavailable", quote_id=str(quote_id))
            return PaymentLinkResult(None, NoLinkReason.GATEWAY_UNAVAILABLE)
        except PaymentGatewayRejectedError:
            log.error("payment_link_gateway_rejected", quote_id=str(quote_id))
            return PaymentLinkResult(None, NoLinkReason.GATEWAY_REJECTED)

        async with self._unit_of_work() as tx:
            locked = await tx.quotes.get_by_id_for_update(quote_id)
            if locked is None or locked.is_terminal:
                # Se canceló o venció mientras se creaba la preferencia: no se ofrece el link.
                return PaymentLinkResult(None, NoLinkReason.QUOTE_NOT_OPEN)
            concurrent = await tx.payment_links.get_by_quote_id(quote_id, for_update=True)
            if concurrent is not None:
                return self._existing(concurrent, now)
            link = PaymentLink(
                quote_id=quote_id,
                preference_id=preference.preference_id,
                checkout_url=preference.checkout_url,
                expires_at=expires_at,
            )
            await tx.payment_links.add(link)
            # La disponibilidad se acaba de validar al cotizar: no se pasa por PayAdvance (9.1).
            locked.start_payment(now)
            await tx.quotes.save(locked)
        log.info("payment_link_created", quote_id=str(quote_id), expires_at=expires_at.isoformat())
        return PaymentLinkResult(link)

    @staticmethod
    def _existing(link: PaymentLink, now: datetime) -> PaymentLinkResult:
        if link.is_active_at(now):
            return PaymentLinkResult(link)
        return PaymentLinkResult(None, NoLinkReason.LINK_CLOSED)


def _description(quote: Quote) -> str:
    return f"Adelanto del evento del {quote.event_date:%d/%m/%Y}"
