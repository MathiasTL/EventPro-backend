"""Errores puros de las transiciones del evento."""

from app.domain.exceptions.resource_exceptions import DomainError


class InvalidEventStateError(DomainError):
    code = "invalid-event-state"


class BalancePendingError(DomainError):
    code = "balance-pending"


class ExtensionPaymentMismatchError(DomainError):
    code = "extension-payment-mismatch"


class EventResourceConflictError(DomainError):
    code = "extension-resource-conflict"


class BalanceAmountMismatchError(DomainError):
    code = "balance-amount-mismatch"


class CrewScheduleOverlapError(DomainError):
    code = "crew-schedule-overlap"


class TransitIntervalInsufficientError(DomainError):
    code = "transit-interval-insufficient"

    def __init__(self, *, minimum_interval_minutes: int, available_interval_minutes: int) -> None:
        super().__init__(
            f"El traslado del elenco requiere {minimum_interval_minutes} minutos y solo hay "
            f"{available_interval_minutes} disponibles."
        )
        self.minimum_interval_minutes = minimum_interval_minutes
        self.available_interval_minutes = available_interval_minutes
