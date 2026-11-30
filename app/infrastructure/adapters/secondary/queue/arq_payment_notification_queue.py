"""Cola de pagos notificados por Mercado Pago sobre arq (spec 10, 4.1).

Define el nombre del trabajo (el worker lo importa desde aquí) y el adaptador con el que la API
encola cada notificación verificada.
"""

from arq.connections import ArqRedis

PROCESS_MERCADO_PAGO_PAYMENT_JOB = "process_mercado_pago_payment"


def payment_job_id(mp_payment_id: str) -> str:
    return f"mp:{mp_payment_id}"


class ArqPaymentNotificationQueue:
    """Implementa ``IPaymentNotificationQueuePort`` encolando ``process_mercado_pago_payment``."""

    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool

    async def enqueue(self, mp_payment_id: str) -> None:
        # ``_job_id`` evita dos trabajos del mismo pago en cola a la vez; arq devuelve ``None`` si
        # ya existe y no es un error. El trabajo no guarda resultado (``keep_result=0``), así que
        # una notificación posterior del mismo pago (pendiente y luego aprobado) vuelve a encolar.
        await self._pool.enqueue_job(
            PROCESS_MERCADO_PAGO_PAYMENT_JOB,
            mp_payment_id,
            _job_id=payment_job_id(mp_payment_id),
        )
