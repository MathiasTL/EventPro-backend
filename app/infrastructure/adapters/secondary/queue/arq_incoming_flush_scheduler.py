"""Agenda en arq la revisión diferida del grupo de mensajes de una conversación.

Define el nombre del trabajo (el worker lo importa desde aquí) y el adaptador con el que
``DebounceIncomingMessage`` lo encola.
"""

from arq.connections import ArqRedis

# Nombre con el que el worker registra el trabajo y con el que se encola.
FLUSH_INCOMING_MESSAGES_JOB = "flush_incoming_messages"


class ArqIncomingFlushScheduler:
    """Implementa ``IIncomingFlushSchedulerPort`` encolando ``flush_incoming_messages``."""

    def __init__(self, pool: ArqRedis) -> None:
        self._pool = pool

    async def schedule(self, conversation_id: int, *, defer_seconds: float, job_key: str) -> None:
        # Los argumentos coinciden con ``flush_incoming_messages(ctx, conversation_id)``.
        # Con ``keep_result=0`` arq reutiliza un ``_job_id`` en cuanto su trabajo termina, y
        # mientras sigue en cola un ``_job_id`` repetido devuelve ``None`` (no es un error). Por
        # eso cada revisión lleva una clave propia (mensaje, tope, cierre o espera): ninguna se
        # descarta por colisionar con la de otro mensaje.
        await self._pool.enqueue_job(
            FLUSH_INCOMING_MESSAGES_JOB,
            conversation_id,
            _job_id=f"bot-flush:{conversation_id}:{job_key}",
            _defer_by=defer_seconds,
        )
