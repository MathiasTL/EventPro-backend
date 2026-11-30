"""Errores del puerto de la pasarela de pagos (Mercado Pago, spec 10)."""

from app.domain.exceptions.resource_exceptions import DomainError


class PaymentGatewayUnavailableError(DomainError):
    """Falla transitoria (timeout, red, 429 o 5xx): se puede reintentar más tarde.

    El webhook responde 5xx para que Mercado Pago reintente y la consulta periódica es el respaldo.
    """

    code = "payment-gateway-unavailable"


class PaymentGatewayRejectedError(DomainError):
    """Mercado Pago rechazó la petición (4xx): reintentar igual no cambia el resultado."""

    code = "payment-gateway-rejected"
