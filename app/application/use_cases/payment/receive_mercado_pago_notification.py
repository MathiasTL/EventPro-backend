"""Recibe una notificación de pago de Mercado Pago ya verificada: deduplica y encola (spec 10).

El orden es la regla: una notificación reclamada que no pudo encolarse se libera, para que el
reintento de Mercado Pago (que recibe un 503) sí se procese. El aviso no se interpreta aquí: el
worker consulta el pago con ``ProcessMercadoPagoPayment``.
"""

from app.application.ports.output.event_dedup_port import IEventDedupPort
from app.application.ports.output.payment_notification_queue_port import (
    IPaymentNotificationQueuePort,
)
from app.core.logging import get_logger

# Mercado Pago reintenta durante horas; dos días cubren sus reintentos y reenvíos manuales.
NOTIFICATION_DEDUP_TTL_SECONDS = 172_800


class PaymentNotificationNotQueuedError(Exception):
    """La notificación no pudo reclamarse o encolarse; el webhook responde 503.

    Solo guarda el tipo de la causa, nunca el cuerpo ni la firma.
    """

    def __init__(self, error_type: str) -> None:
        super().__init__("No se pudo encolar la notificación de Mercado Pago.")
        self.error_type = error_type


class ReceiveMercadoPagoNotification:
    def __init__(self, dedup: IEventDedupPort, queue: IPaymentNotificationQueuePort) -> None:
        self._dedup = dedup
        self._queue = queue

    async def execute(self, *, mp_payment_id: str, notification_id: str | None) -> bool:
        """``True`` si se encoló, ``False`` si la notificación ya se había recibido.

        Sin ``notification_id`` (``x-request-id``) no hay deduplicación por aviso: queda la del
        trabajo en cola y la idempotencia de ``ProcessMercadoPagoPayment``.
        """

        if notification_id is not None:
            try:
                claimed = await self._dedup.claim(
                    notification_id, ttl_seconds=NOTIFICATION_DEDUP_TTL_SECONDS
                )
            except Exception as exc:
                raise PaymentNotificationNotQueuedError(type(exc).__name__) from exc
            if not claimed:
                return False
        try:
            await self._queue.enqueue(mp_payment_id)
        except Exception as exc:
            if notification_id is not None:
                await self._release(notification_id)
            raise PaymentNotificationNotQueuedError(type(exc).__name__) from exc
        return True

    async def _release(self, notification_id: str) -> None:
        try:
            await self._dedup.release(notification_id)
        except Exception as exc:
            get_logger("mercado_pago_webhook").warning(
                "mercado_pago_notification_release_failed", error_type=type(exc).__name__
            )
