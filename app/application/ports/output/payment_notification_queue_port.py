from typing import Protocol


class IPaymentNotificationQueuePort(Protocol):
    """Cola donde espera un pago de Mercado Pago notificado hasta que lo procesa el worker."""

    async def enqueue(self, mp_payment_id: str) -> None:
        """Encola el procesamiento del pago; mientras está en cola, repetirlo no lo duplica.

        Lanza la excepción de la infraestructura si la cola no está disponible; el caso de uso la
        traduce.
        """
