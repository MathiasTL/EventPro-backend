from typing import Protocol

from app.application.dtos.payment_attention_dto import PaymentAttention


class IPaymentAttentionPort(Protocol):
    """Avisa al encargado en tiempo real que un pago necesita su atención (spec 10, 4.5).

    El indicador persistente es la consulta ``GET /payments?attention=true``; este aviso solo
    la complementa. Se llama después de confirmar la transacción y nunca lanza.
    """

    async def notify(self, attention: PaymentAttention) -> None: ...
