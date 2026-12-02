"""Traducción entre la aplicación y los cuerpos JSON de Mercado Pago (spec 10, 4.1 y D3).

Las fechas se envían en ISO 8601 con milisegundos y el desfase horario de America/Lima.
"""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.application.dtos.payment_gateway_dto import (
    CreatedPaymentPreference,
    GatewayPayment,
    PaymentPreferenceRequest,
)
from app.domain.entities.payment_link import LIMA

# Límite de Mercado Pago para el título del ítem.
MAX_ITEM_TITLE_LENGTH = 256


class InvalidGatewayPayloadError(ValueError):
    """La respuesta de Mercado Pago no tiene la forma esperada; lleva solo el campo, no datos."""


def format_mp_datetime(instant: datetime) -> str:
    """``2026-12-02T09:00:00.000-05:00``."""

    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError("La fecha para Mercado Pago debe tener zona horaria")
    return instant.astimezone(LIMA).isoformat(timespec="milliseconds")


def idempotency_key_for_preference(request: PaymentPreferenceRequest) -> str:
    """Una preferencia por cotización: reintentar la misma creación no duplica el link."""

    return f"eventpro-preference-{request.quote_id}"


def build_preference_payload(
    request: PaymentPreferenceRequest,
    *,
    notification_url: str | None,
    back_url: str | None,
) -> dict[str, Any]:
    if request.amount.currency != "PEN":
        raise ValueError("El adelanto con Mercado Pago se cobra en PEN")
    if request.amount.amount <= 0:
        raise ValueError("El monto del adelanto debe ser positivo")
    title = request.description.strip()[:MAX_ITEM_TITLE_LENGTH]
    if not title:
        raise ValueError("La preferencia exige una descripción")
    reference = str(request.quote_id)
    payload: dict[str, Any] = {
        "items": [
            {
                "id": reference,
                "title": title,
                "quantity": 1,
                "currency_id": "PEN",
                # JSON no admite Decimal; con dos decimales el float conserva el monto exacto.
                "unit_price": float(request.amount.amount),
            }
        ],
        "external_reference": reference,
        "expires": True,
        "expiration_date_to": format_mp_datetime(request.expires_at),
        # Aprobado o rechazado al instante: sin pagos pendientes que se acrediten tarde (4.8).
        "binary_mode": True,
    }
    if notification_url:
        payload["notification_url"] = notification_url
    if back_url:
        payload["back_urls"] = {"success": back_url, "failure": back_url, "pending": back_url}
        payload["auto_return"] = "approved"
    return payload


def build_expire_preference_payload(at: datetime) -> dict[str, Any]:
    return {"expires": True, "expiration_date_to": format_mp_datetime(at)}


def parse_preference(body: dict[str, Any]) -> CreatedPaymentPreference:
    preference_id = body.get("id")
    checkout_url = body.get("init_point")
    if not isinstance(preference_id, str) or not preference_id.strip():
        raise InvalidGatewayPayloadError("preference.id")
    if not isinstance(checkout_url, str) or not checkout_url.startswith("https://"):
        raise InvalidGatewayPayloadError("preference.init_point")
    return CreatedPaymentPreference(preference_id=preference_id, checkout_url=checkout_url)


def parse_payment(body: dict[str, Any]) -> GatewayPayment:
    raw_id = body.get("id")
    if isinstance(raw_id, bool) or not isinstance(raw_id, int | str) or not str(raw_id).strip():
        raise InvalidGatewayPayloadError("payment.id")
    status = body.get("status")
    if not isinstance(status, str) or not status:
        raise InvalidGatewayPayloadError("payment.status")
    currency = body.get("currency_id")
    if not isinstance(currency, str) or not currency:
        raise InvalidGatewayPayloadError("payment.currency_id")
    reference = body.get("external_reference")
    detail = body.get("status_detail")
    return GatewayPayment(
        mp_payment_id=str(raw_id),
        status=status,
        status_detail=detail if isinstance(detail, str) else None,
        amount=_parse_amount(body.get("transaction_amount")),
        currency=currency,
        external_reference=reference if isinstance(reference, str) and reference else None,
        date_approved=_parse_datetime(body.get("date_approved")),
    )


def parse_payment_search(body: dict[str, Any]) -> list[GatewayPayment]:
    results = body.get("results")
    if not isinstance(results, list) or not all(isinstance(item, dict) for item in results):
        raise InvalidGatewayPayloadError("search.results")
    return [parse_payment(item) for item in results]


def _parse_amount(value: object) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        raise InvalidGatewayPayloadError("payment.transaction_amount")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise InvalidGatewayPayloadError("payment.transaction_amount") from None
    if not amount.is_finite():
        raise InvalidGatewayPayloadError("payment.transaction_amount")
    return amount


def _parse_datetime(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise InvalidGatewayPayloadError("payment.date_approved")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidGatewayPayloadError("payment.date_approved") from None
    if parsed.tzinfo is None:
        raise InvalidGatewayPayloadError("payment.date_approved")
    return parsed
