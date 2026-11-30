"""Deduplicación de eventos recibidos por webhook sobre Redis (``SET NX EX`` y ``DEL``)."""

from redis.asyncio import Redis

KEY_PREFIX = "eventpro:chatwoot:webhook:"
MERCADO_PAGO_KEY_PREFIX = "eventpro:mercadopago:webhook:"
# Avisos al encargado que podrían repetirse (spec 10, 4.5).
PAYMENT_ATTENTION_PREFIX = "eventpro:payments:attention:"


class RedisEventDedupAdapter:
    """Implementa ``IEventDedupPort``: la clave existe mientras el evento cuenta como recibido.

    Cada webhook usa su propio prefijo para que los ids de un origen no choquen con los de otro.
    """

    def __init__(self, client: Redis, *, key_prefix: str = KEY_PREFIX) -> None:
        self._client = client
        self._prefix = key_prefix

    async def claim(self, event_id: str, *, ttl_seconds: int) -> bool:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds debe ser mayor que cero")
        # ``SET NX`` es atómico: de varias recepciones simultáneas solo una obtiene la clave.
        return bool(
            await self._client.set(f"{self._prefix}{event_id}", "1", nx=True, ex=ttl_seconds)
        )

    async def release(self, event_id: str) -> None:
        await self._client.delete(f"{self._prefix}{event_id}")
