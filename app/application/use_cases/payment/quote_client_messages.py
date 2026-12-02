"""Mensaje al cliente de una cotización dentro de la transacción del pago (spec 10, 4.9).

La conversación sale de ``conversation_links.quote_id`` (C10) y el teléfono, del cliente
vinculado. El mensaje va al outbox con la misma sesión: si el pago se confirma, el mensaje
queda; si se revierte, tampoco queda el mensaje.
"""

from uuid import UUID

from app.application.ports.output.client_repository_port import IClientRepositoryPort
from app.application.ports.output.conversation_link_repository_port import (
    IConversationLinkRepositoryPort,
)
from app.application.use_cases.messaging.enqueue_message import EnqueueMessage
from app.domain.value_objects.outbox import MessageType


class QuoteClientMessages:
    def __init__(
        self,
        links: IConversationLinkRepositoryPort,
        clients: IClientRepositoryPort,
        enqueue: EnqueueMessage,
    ) -> None:
        self._links = links
        self._clients = clients
        self._enqueue = enqueue

    async def send(self, quote_id: UUID, text: str) -> int | None:
        link = await self._links.find_by_quote_id(quote_id)
        if link is None or link.client_id is None:
            return None
        client = await self._clients.get_by_id(link.client_id)
        if client is None:
            return None
        await self._enqueue.execute(
            recipient=client.phone, message_type=MessageType.TEXT, payload={"body": text}
        )
        return link.chatwoot_conversation_id
