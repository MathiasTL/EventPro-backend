"""Traducción del cupo evaluado al motivo de revisión manual del adelanto (spec 10, C6)."""

from app.application.dtos.availability_dto import AvailabilityStatus
from app.domain.entities.payment import ManualReviewReason


def review_reason_for(availability: AvailabilityStatus | None) -> ManualReviewReason:
    """``CONFLICT`` exige revalidar al aprobar; el resto es el sobrecupo de siempre."""

    if availability is AvailabilityStatus.CONFLICT:
        return ManualReviewReason.CONFLICT
    return ManualReviewReason.OVERBOOKED
