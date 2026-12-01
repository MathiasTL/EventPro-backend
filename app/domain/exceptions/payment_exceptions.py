"""Errores puros de las transiciones de Payment."""

from app.domain.exceptions.resource_exceptions import DomainError


class InvalidPaymentStateError(DomainError):
    code = "invalid-payment-state"


class SlotStillInConflictError(DomainError):
    """El horario sigue en ``CONFLICT`` al aprobar; hace falta una ``resolution_note`` (C6)."""

    code = "slot-still-in-conflict"


class AdvanceAlreadyVerifiedError(InvalidPaymentStateError):
    """La cotización ya tiene un adelanto ``VERIFIED``: no puede haber dos (revisión del PR #64)."""

    code = "advance-already-verified"

    def __init__(
        self,
        message: str = (
            "La cotización ya tiene un adelanto verificado. Marca este pago como duplicado para "
            "devolverlo o recházalo con un motivo."
        ),
    ) -> None:
        super().__init__(message)
