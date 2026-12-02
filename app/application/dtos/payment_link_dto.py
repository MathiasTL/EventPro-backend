"""Resultados del link de pago y de la comprobación "ya pagué" (spec 10, 4.1 y 4.2)."""

from dataclasses import dataclass
from enum import StrEnum

from app.domain.entities.payment_link import PaymentLink


class NoLinkReason(StrEnum):
    GATEWAY_DISABLED = "GATEWAY_DISABLED"
    GATEWAY_UNAVAILABLE = "GATEWAY_UNAVAILABLE"
    GATEWAY_REJECTED = "GATEWAY_REJECTED"
    VALIDITY_TOO_SHORT = "VALIDITY_TOO_SHORT"
    QUOTE_NOT_FOUND = "QUOTE_NOT_FOUND"
    QUOTE_NOT_OPEN = "QUOTE_NOT_OPEN"
    # La cotización ya tuvo un link que se anuló o venció; no se crea otro (D4).
    LINK_CLOSED = "LINK_CLOSED"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"


@dataclass(frozen=True)
class PaymentLinkResult:
    link: PaymentLink | None
    reason: NoLinkReason | None = None

    @property
    def created(self) -> bool:
        return self.link is not None

    @property
    def needs_manager(self) -> bool:
        """Sin link por una falla o vigencia corta: se avisa al encargado (4.5).

        Sin credenciales o con la función apagada no hay aviso: es la configuración (sección 8).
        """

        return self.link is None and self.reason is not NoLinkReason.GATEWAY_DISABLED


class PaymentCheckStatus(StrEnum):
    """Qué responder cuando el cliente dice que ya pagó."""

    APPROVED = "APPROVED"
    # Ya estaba aprobado (por el webhook, el cron o un "ya pagué" anterior): el cliente ya
    # recibió "Pago aprobado" y no se le repite.
    ALREADY_APPROVED = "ALREADY_APPROVED"
    # El pago llegó pero queda en revisión manual (sobrecupo, conflicto o discrepancia).
    CONFIRMING = "CONFIRMING"
    DUPLICATE = "DUPLICATE"
    NOT_FOUND = "NOT_FOUND"
    # Mercado Pago no respondió: para el cliente es como si aún no se reflejara.
    UNAVAILABLE = "UNAVAILABLE"
    # Sin pasarela (desactivada o sin credenciales): no hay dónde buscar; el bot responde como
    # en develop (``ALREADY_PAID``), sin contar el intento ni avisar al encargado.
    GATEWAY_DISABLED = "GATEWAY_DISABLED"


@dataclass(frozen=True)
class PaymentCheckResult:
    status: PaymentCheckStatus
    # La cotización venció o se cerró sin pago: hay que preparar una nueva (4.7).
    quote_expired: bool = False
    # El procesamiento ya encoló la respuesta al cliente en la transacción del pago: el bot no
    # la repite en su turno.
    client_notified: bool = False
    # El pago ya estaba registrado antes de esta comprobación (``ALREADY_PROCESSED``): el
    # cliente ya recibió el aviso, así que solo corresponde un recordatorio.
    repeated: bool = False

    @property
    def found(self) -> bool:
        return self.status in (
            PaymentCheckStatus.APPROVED,
            PaymentCheckStatus.ALREADY_APPROVED,
            PaymentCheckStatus.CONFIRMING,
            PaymentCheckStatus.DUPLICATE,
        )
