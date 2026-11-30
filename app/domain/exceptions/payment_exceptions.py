"""Errores puros de las transiciones de Payment."""

from app.domain.exceptions.resource_exceptions import DomainError


class InvalidPaymentStateError(DomainError):
    code = "invalid-payment-state"


class SlotStillInConflictError(DomainError):
    """El horario sigue en ``CONFLICT`` al aprobar; hace falta una ``resolution_note`` (C6)."""

    code = "slot-still-in-conflict"
