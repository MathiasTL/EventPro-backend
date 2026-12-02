"""Medio de pago que el personal puede elegir.

``UNSPECIFIED`` solo lo asigna el bot y ``MERCADO_PAGO`` solo el sistema, al confirmar el pago
consultado en Mercado Pago (spec 10). Al devolver un pago, en cambio, ``MERCADO_PAGO`` es válido:
un duplicado del link se devuelve por el mismo medio (punto 8 de la revisión del PR #64).
"""

from typing import Annotated

from pydantic import AfterValidator

from app.domain.entities.payment import PaymentMethod


def _reject_unspecified(value: PaymentMethod) -> PaymentMethod:
    if value is PaymentMethod.UNSPECIFIED:
        raise ValueError("Elige el medio de pago real; UNSPECIFIED solo lo asigna el bot.")
    return value


def _reject_system_methods(value: PaymentMethod) -> PaymentMethod:
    _reject_unspecified(value)
    if value is PaymentMethod.MERCADO_PAGO:
        raise ValueError("MERCADO_PAGO lo registra el sistema al confirmar el pago del link.")
    return value


StaffPaymentMethod = Annotated[PaymentMethod, AfterValidator(_reject_system_methods)]
# Medio de una devolución: el del personal o ``MERCADO_PAGO``; nunca ``UNSPECIFIED``.
RefundMethod = Annotated[PaymentMethod, AfterValidator(_reject_unspecified)]
