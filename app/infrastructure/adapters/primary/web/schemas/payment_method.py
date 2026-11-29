"""Medio de pago que el personal puede elegir.

``UNSPECIFIED`` solo lo asigna el bot y ``MERCADO_PAGO`` solo el sistema, al confirmar el pago
consultado en Mercado Pago (spec 10).
"""

from typing import Annotated

from pydantic import AfterValidator

from app.domain.entities.payment import PaymentMethod


def _reject_system_methods(value: PaymentMethod) -> PaymentMethod:
    if value is PaymentMethod.UNSPECIFIED:
        raise ValueError("Elige el medio de pago real; UNSPECIFIED solo lo asigna el bot.")
    if value is PaymentMethod.MERCADO_PAGO:
        raise ValueError("MERCADO_PAGO lo registra el sistema al confirmar el pago del link.")
    return value


StaffPaymentMethod = Annotated[PaymentMethod, AfterValidator(_reject_system_methods)]
