"""Adaptador de Mercado Pago: forma de las peticiones y mapeo de las respuestas (spec 10).

Sin llamadas reales: ``httpx.MockTransport`` responde con cuerpos como los de la API.
"""

import json
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from structlog.testing import capture_logs

from app.application.dtos.payment_gateway_dto import PaymentPreferenceRequest
from app.application.ports.output.payment_gateway_port import IPaymentGatewayPort
from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.domain.value_objects.money import Money
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_adapter import (  # noqa: E501
    MercadoPagoPaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_client import (  # noqa: E501
    MercadoPagoClient,
    build_mercado_pago_http_client,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_payloads import (  # noqa: E501
    build_preference_payload,
    format_mp_datetime,
)

_TOKEN = "APP_USR-test-token-0001"
_QUOTE_ID = UUID("6f1c2e9a-0000-4000-8000-000000000001")
_EXPIRES_AT = datetime(2026, 12, 2, 14, 0, tzinfo=UTC)  # 09:00 en Lima
_NOTIFICATION_URL = "https://eventpro.example.org/api/v1/webhooks/mercado-pago"
_BACK_URL = "https://eventpro.example.org/pago"
_CHECKOUT_URL = "https://www.mercadopago.com.pe/checkout/v1/redirect?pref_id=123-abc"

Handler = Callable[[httpx.Request], httpx.Response]


def _adapter(handler: Handler, **options: str) -> MercadoPagoPaymentGatewayAdapter:
    http = build_mercado_pago_http_client(
        timeout_seconds=1, connect_timeout_seconds=1, transport=httpx.MockTransport(handler)
    )
    return MercadoPagoPaymentGatewayAdapter(MercadoPagoClient(http, access_token=_TOKEN), **options)


def _recording(response: httpx.Response) -> tuple[Handler, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return response

    return handler, seen


def _request(**changes: Any) -> PaymentPreferenceRequest:
    values: dict[str, Any] = {
        "quote_id": _QUOTE_ID,
        "amount": Money(Decimal("120.50")),
        "description": "Adelanto de la cotización COT-0001",
        "expires_at": _EXPIRES_AT,
    }
    values.update(changes)
    return PaymentPreferenceRequest(**values)


def _payment_body(**changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "id": 1234567890,
        "status": "approved",
        "status_detail": "accredited",
        "transaction_amount": 120.5,
        "currency_id": "PEN",
        "external_reference": str(_QUOTE_ID),
        "date_approved": "2026-12-01T10:30:00.000-05:00",
        "payer": {"email": "cliente@example.com"},
    }
    body.update(changes)
    return body


def test_adapter_satisfies_the_port() -> None:
    adapter: IPaymentGatewayPort = _adapter(lambda _: httpx.Response(200, json={}))
    assert adapter is not None


# --- Preferencia ---------------------------------------------------------------------------


async def test_create_preference_sends_the_checkout_pro_payload() -> None:
    handler, seen = _recording(
        httpx.Response(201, json={"id": "123-abc", "init_point": _CHECKOUT_URL})
    )
    adapter = _adapter(handler, notification_url=_NOTIFICATION_URL, back_url=_BACK_URL)

    created = await adapter.create_preference(_request())

    assert created.preference_id == "123-abc"
    assert created.checkout_url == _CHECKOUT_URL
    request = seen[0]
    assert request.method == "POST"
    assert request.url.path == "/checkout/preferences"
    assert request.headers["X-Idempotency-Key"] == f"eventpro-preference-{_QUOTE_ID}"
    assert json.loads(request.content) == {
        "items": [
            {
                "id": str(_QUOTE_ID),
                "title": "Adelanto de la cotización COT-0001",
                "quantity": 1,
                "currency_id": "PEN",
                "unit_price": 120.5,
            }
        ],
        "external_reference": str(_QUOTE_ID),
        "expires": True,
        "expiration_date_to": "2026-12-02T09:00:00.000-05:00",
        "binary_mode": True,
        "notification_url": _NOTIFICATION_URL,
        "back_urls": {"success": _BACK_URL, "failure": _BACK_URL, "pending": _BACK_URL},
        "auto_return": "approved",
    }


async def test_optional_urls_are_left_out_when_not_configured() -> None:
    handler, seen = _recording(
        httpx.Response(201, json={"id": "123-abc", "init_point": _CHECKOUT_URL})
    )
    await _adapter(handler, notification_url="", back_url="").create_preference(_request())

    payload = json.loads(seen[0].content)
    assert "notification_url" not in payload
    assert "back_urls" not in payload
    assert "auto_return" not in payload


@pytest.mark.parametrize(
    "body",
    [
        {"init_point": _CHECKOUT_URL},
        {"id": "", "init_point": _CHECKOUT_URL},
        {"id": "123-abc"},
        {"id": "123-abc", "init_point": "http://insecure.example/pay"},
    ],
)
async def test_preference_without_id_or_https_url_is_unexpected(body: dict[str, Any]) -> None:
    adapter = _adapter(lambda _: httpx.Response(201, json=body))
    with capture_logs() as logs, pytest.raises(PaymentGatewayUnavailableError):
        await adapter.create_preference(_request())
    assert logs[0]["event"] == "mercado_pago_unexpected_response"
    assert logs[0]["operation"] == "create_preference"


async def test_preference_endpoint_not_found_is_unexpected() -> None:
    adapter = _adapter(lambda _: httpx.Response(404, json={}))
    with pytest.raises(PaymentGatewayUnavailableError):
        await adapter.create_preference(_request())


async def test_mercado_pago_down_does_not_crash_the_link_creation() -> None:
    """DoD 4.3: un 500 llega como error de dominio controlado, sin excepciones de httpx."""

    adapter = _adapter(lambda _: httpx.Response(500, text="Internal Server Error"))
    with capture_logs() as logs, pytest.raises(PaymentGatewayUnavailableError) as raised:
        await adapter.create_preference(_request())

    assert raised.value.code == "payment-gateway-unavailable"
    assert _TOKEN not in repr(logs) + str(raised.value)


async def test_preference_rejected_by_mercado_pago() -> None:
    adapter = _adapter(lambda _: httpx.Response(400, json={"message": "invalid items"}))
    with pytest.raises(PaymentGatewayRejectedError):
        await adapter.create_preference(_request())


def test_expiration_keeps_the_lima_offset_for_any_input_zone() -> None:
    assert format_mp_datetime(datetime(2026, 12, 2, 5, 30, tzinfo=UTC)) == (
        "2026-12-02T00:30:00.000-05:00"
    )
    with pytest.raises(ValueError, match="zona horaria"):
        format_mp_datetime(datetime(2026, 12, 2, 5, 30))


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"amount": Money(Decimal("120.00"), "USD")}, "PEN"),
        ({"amount": Money(Decimal("0.00"))}, "positivo"),
        ({"description": "   "}, "descripción"),
    ],
)
def test_invalid_preference_requests_fail_before_calling(
    changes: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        build_preference_payload(_request(**changes), notification_url=None, back_url=None)


def test_long_descriptions_are_truncated_to_the_item_limit() -> None:
    payload = build_preference_payload(
        _request(description="x" * 300), notification_url=None, back_url=None
    )
    assert len(payload["items"][0]["title"]) == 256


# --- Pagos ---------------------------------------------------------------------------------


async def test_get_payment_maps_the_api_response() -> None:
    handler, seen = _recording(httpx.Response(200, json=_payment_body()))

    payment = await _adapter(handler).get_payment("1234567890")

    assert seen[0].method == "GET"
    assert seen[0].url.path == "/v1/payments/1234567890"
    assert payment is not None
    assert payment.mp_payment_id == "1234567890"
    assert payment.is_approved
    assert payment.status_detail == "accredited"
    assert payment.amount == Decimal("120.5")
    assert payment.currency == "PEN"
    assert payment.external_reference == str(_QUOTE_ID)
    assert payment.date_approved == datetime(2026, 12, 1, 15, 30, tzinfo=UTC)


async def test_pending_payment_without_approval_date() -> None:
    body = _payment_body(
        status="rejected", status_detail=None, date_approved=None, external_reference=""
    )
    payment = await _adapter(lambda _: httpx.Response(200, json=body)).get_payment("1")

    assert payment is not None
    assert not payment.is_approved
    assert payment.date_approved is None
    assert payment.status_detail is None
    assert payment.external_reference is None


async def test_unknown_payment_is_none() -> None:
    assert await _adapter(lambda _: httpx.Response(404, json={})).get_payment("1") is None


@pytest.mark.parametrize("payment_id", ["", "abc", "1/../../users", "12 34"])
async def test_non_numeric_payment_ids_are_rejected_without_a_request(payment_id: str) -> None:
    handler, seen = _recording(httpx.Response(200, json=_payment_body()))
    with pytest.raises(PaymentGatewayRejectedError):
        await _adapter(handler).get_payment(payment_id)
    assert seen == []


@pytest.mark.parametrize(
    "changes",
    [
        {"id": None},
        {"id": True},
        {"status": ""},
        {"currency_id": None},
        {"transaction_amount": "no-es-monto"},
        {"transaction_amount": None},
        {"transaction_amount": "NaN"},
        {"date_approved": "ayer"},
        {"date_approved": "2026-12-01T10:30:00"},
        {"date_approved": 1733065800},
    ],
)
async def test_malformed_payments_are_unexpected(changes: dict[str, Any]) -> None:
    adapter = _adapter(lambda _: httpx.Response(200, json=_payment_body(**changes)))
    with capture_logs() as logs, pytest.raises(PaymentGatewayUnavailableError):
        await adapter.get_payment("1")
    assert logs[0]["event"] == "mercado_pago_unexpected_response"
    assert "cliente@example.com" not in repr(logs)


@pytest.mark.parametrize("status", [500, 503])
async def test_get_payment_transient_failure(status: int) -> None:
    with pytest.raises(PaymentGatewayUnavailableError):
        await _adapter(lambda _: httpx.Response(status)).get_payment("1")


async def test_get_payment_timeout_is_transient() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(PaymentGatewayUnavailableError, match="a tiempo"):
        await _adapter(handler).get_payment("1")


async def test_search_payments_by_external_reference() -> None:
    body = {"results": [_payment_body(id=2), _payment_body(id=1, status="rejected")]}
    handler, seen = _recording(httpx.Response(200, json=body))

    payments = await _adapter(handler).search_payments(str(_QUOTE_ID))

    assert [p.mp_payment_id for p in payments] == ["2", "1"]
    request = seen[0]
    assert request.url.path == "/v1/payments/search"
    assert dict(request.url.params) == {
        "external_reference": str(_QUOTE_ID),
        "sort": "date_created",
        "criteria": "desc",
        "limit": "30",
    }


async def test_search_without_results_is_empty() -> None:
    adapter = _adapter(lambda _: httpx.Response(200, json={"results": []}))
    assert await adapter.search_payments(str(_QUOTE_ID)) == []
    adapter = _adapter(lambda _: httpx.Response(404, json={}))
    assert await adapter.search_payments(str(_QUOTE_ID)) == []


@pytest.mark.parametrize("body", [{}, {"results": "x"}, {"results": [1]}])
async def test_malformed_search_is_unexpected(body: dict[str, Any]) -> None:
    with pytest.raises(PaymentGatewayUnavailableError):
        await _adapter(lambda _: httpx.Response(200, json=body)).search_payments("x")


# --- Vencimiento anticipado -------------------------------------------------------------------


async def test_expire_preference_moves_the_deadline() -> None:
    handler, seen = _recording(httpx.Response(200, json={"id": "123-abc"}))

    await _adapter(handler).expire_preference(
        "123-abc", at=datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
    )

    request = seen[0]
    assert request.method == "PUT"
    assert request.url.path == "/checkout/preferences/123-abc"
    assert json.loads(request.content) == {
        "expires": True,
        "expiration_date_to": "2026-12-01T10:00:00.000-05:00",
    }


async def test_expire_preference_escapes_the_id() -> None:
    handler, seen = _recording(httpx.Response(200, json={}))
    await _adapter(handler).expire_preference("a/b", at=datetime(2026, 12, 1, tzinfo=UTC))
    assert seen[0].url.raw_path == b"/checkout/preferences/a%2Fb"


async def test_expire_unknown_preference_is_rejected() -> None:
    with pytest.raises(PaymentGatewayRejectedError):
        await _adapter(lambda _: httpx.Response(404, json={})).expire_preference(
            "x", at=datetime(2026, 12, 1, tzinfo=UTC)
        )
