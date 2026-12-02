"""Aviso ``payment.attention_required`` al panel del encargado (spec 10, 4.5).

Viaja por el mismo publicador SSE que los eventos de la bandeja. No saca al bot de la
conversación: el cliente sigue atendido y el encargado revisa el pago desde el panel, donde la
consulta de pagos pendientes de validar es el indicador persistente. Es de mejor esfuerzo:
una falla se registra y nunca rompe el pago ni el turno del bot.
"""

from typing import Any

from app.application.dtos.conversation_event_dto import ConversationEvent, ConversationEventType
from app.application.dtos.payment_attention_dto import PaymentAttention
from app.application.ports.output.conversation_event_publisher_port import (
    IConversationEventPublisherPort,
)
from app.application.ports.output.conversation_link_unit_of_work_port import (
    ConversationLinkUnitOfWork,
)
from app.application.ports.output.event_dedup_port import IEventDedupPort
from app.core.logging import get_logger

# Un aviso repetido se descarta durante dos días: cubre la vigencia de un link (24 h como máximo)
# y la ventana en que la consulta periódica reintenta un contrato fallido (48 h).
DEDUP_TTL_SECONDS = 48 * 60 * 60


def payment_attention_event(attention: PaymentAttention) -> ConversationEvent:
    data: dict[str, Any] = {
        "payment_id": str(attention.payment_id) if attention.payment_id else None,
        "quote_id": str(attention.quote_id) if attention.quote_id else None,
        "reason": attention.reason.value,
        "conversation_id": attention.conversation_id,
    }
    return ConversationEvent(event=ConversationEventType.PAYMENT_ATTENTION_REQUIRED, data=data)


class PaymentAttentionNotifier:
    def __init__(
        self,
        publisher: IConversationEventPublisherPort,
        *,
        links: ConversationLinkUnitOfWork | None = None,
        dedup: IEventDedupPort | None = None,
    ) -> None:
        self._publisher = publisher
        self._links = links
        self._dedup = dedup

    async def notify(self, attention: PaymentAttention) -> None:
        log = get_logger("payments").bind(
            reason=attention.reason.value,
            quote_id=str(attention.quote_id) if attention.quote_id else None,
        )
        try:
            if attention.dedup_key is not None and self._dedup is not None:
                key = f"{attention.reason.value}:{attention.dedup_key}"
                if not await self._dedup.claim(key, ttl_seconds=DEDUP_TTL_SECONDS):
                    log.info("payment_attention_repeated")
                    return
            if attention.conversation_id is None:
                attention = await self._with_conversation(attention)
            await self._publisher.publish(payment_attention_event(attention))
        except Exception as error:
            log.warning("payment_attention_failed", error_type=type(error).__name__)
            return
        log.info("payment_attention_published", conversation_id=attention.conversation_id)

    async def _with_conversation(self, attention: PaymentAttention) -> PaymentAttention:
        if self._links is None or attention.quote_id is None:
            return attention
        async with self._links() as links:
            link = await links.find_by_quote_id(attention.quote_id)
        if link is None:
            return attention
        return PaymentAttention(
            reason=attention.reason,
            quote_id=attention.quote_id,
            payment_id=attention.payment_id,
            conversation_id=link.chatwoot_conversation_id,
        )
