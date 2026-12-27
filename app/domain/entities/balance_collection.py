"""Reglas puras de la solicitud de cobro del saldo pre-show."""

from decimal import Decimal

from app.domain.entities.event_extension import MAX_AMOUNT
from app.domain.entities.payment import PaymentMethod
from app.domain.exceptions.resource_exceptions import ValidationError
from app.domain.value_objects.money import Money


def validate_balance_terms(amount: Decimal, method: PaymentMethod, reference: str | None) -> Money:
    """Valida la solicitud antes de consultar persistencia o guardar la evidencia."""
    if (
        not isinstance(amount, Decimal)
        or not amount.is_finite()
        or not 0 < amount <= MAX_AMOUNT
        or amount != amount.quantize(Decimal("0.01"))
    ):
        raise ValidationError("El importe debe ser positivo, finito y tener hasta dos decimales.")
    if not isinstance(method, PaymentMethod) or method is PaymentMethod.UNSPECIFIED:
        raise ValidationError("El medio de pago no es válido.")
    if reference is not None and (not reference.strip() or len(reference) > 60):
        raise ValidationError("La referencia debe contener entre 1 y 60 caracteres.")
    return Money(amount)
