from typing import Protocol


class IIncomingFlushSchedulerPort(Protocol):
    """Agenda la revisión diferida del grupo de mensajes de una conversación."""

    async def schedule(self, conversation_id: int, *, defer_seconds: float, job_key: str) -> None:
        """Encola una revisión que se ejecuta tras ``defer_seconds`` (0: de inmediato).

        ``job_key`` identifica la revisión dentro de la conversación: repetir una clave que
        sigue en cola no la duplica, y una clave distinta nunca se descarta en silencio.
        """
