from typing import Protocol
from uuid import UUID


class IRegisterPaymentReceiptPort(Protocol):
    async def execute(self, quote_id: UUID, evidence_path: str) -> UUID:
        """Registra el adelanto de la cotización con el comprobante ya guardado.

        El importe es el adelanto de la cotización y el medio queda sin especificar: el
        encargado lo confirma al verificar. Devuelve el id del pago y no confirma la
        transacción. Lanza
        ``QuoteNotFoundError``, ``QuoteAlreadyConvertedError`` si la cotización ya se convirtió
        (posible pago duplicado), ``InvalidQuoteStateError`` si ya no espera el pago o
        ``ResourceInUseError`` si ya hay un adelanto pendiente o en revisión.
        """
