"""Link de pago y "ya pagué" para los dos motores del bot (spec 10, 4.1 a 4.3 y 4.7).

El agente y el motor de menús comparten estas piezas: crear el link en la transacción del turno,
comprobar el pago y las notas que recibe el encargado al derivar. Las derivaciones de pago usan
el motivo ``PAYMENT_RECEIPT``; el detalle va en la nota del resumen.
"""

from uuid import UUID

from app.application.dtos.payment_link_dto import (
    NoLinkReason,
    PaymentCheckResult,
    PaymentCheckStatus,
    PaymentLinkResult,
)
from app.application.ports.output.bot_unit_of_work_port import BotTransaction

# "Ya pagué" sin pago encontrado: a la segunda vez seguida se deriva a un encargado (US-27).
MAX_PAYMENT_CHECKS = 2

LINK_FAILED_NOTE = "No se pudo crear el link de pago de Mercado Pago"
LINK_TOO_SHORT_NOTE = "Evento cercano: el link de pago tendría menos de 1 hora de vigencia"
PAYMENT_REVIEW_NOTE = "Pago de Mercado Pago recibido y en revisión manual"
PAYMENT_DUPLICATE_NOTE = "Posible pago duplicado en Mercado Pago"
PAYMENT_NOT_FOUND_NOTE = "El cliente dice que pagó y no hay pago en Mercado Pago"


async def create_link(tx: BotTransaction, quote_id: UUID) -> PaymentLinkResult:
    """Link de la cotización recién creada; sin el puerto, se comporta como sin credenciales."""

    if tx.create_payment_link is None:
        return PaymentLinkResult(None, NoLinkReason.GATEWAY_DISABLED)
    return await tx.create_payment_link.execute(quote_id)


async def check(tx: BotTransaction, quote_id: UUID) -> PaymentCheckResult:
    if tx.check_payment is None:
        return PaymentCheckResult(PaymentCheckStatus.NOT_FOUND)
    return await tx.check_payment.execute(quote_id)


def link_note(reason: NoLinkReason | None) -> str:
    if reason is NoLinkReason.VALIDITY_TOO_SHORT:
        return LINK_TOO_SHORT_NOTE
    return LINK_FAILED_NOTE
