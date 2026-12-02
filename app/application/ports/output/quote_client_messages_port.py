from typing import Protocol
from uuid import UUID


class IQuoteClientMessagesPort(Protocol):
    """Mensaje de WhatsApp al cliente de una cotización, en la transacción del llamador."""

    async def send(self, quote_id: UUID, text: str) -> int | None:
        """Encola ``text`` en el outbox para la conversación vinculada a la cotización.

        No confirma: el mensaje se guarda o se descarta con la operación que lo origina.
        Devuelve el id de la conversación, o ``None`` si la cotización no tiene una (por
        ejemplo, una cotización del panel) y no se encoló nada.
        """
