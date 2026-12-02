"""Cliente HTTP de Mercado Pago: autenticación, clasificación de errores y logs sin secretos.

Todas las respuestas salen de ``httpx.MockTransport``: ninguna prueba llama a Mercado Pago.
"""

from collections.abc import Callable

import httpx
import pytest
from structlog.testing import capture_logs

from app.domain.exceptions.payment_gateway_exceptions import (
    PaymentGatewayRejectedError,
    PaymentGatewayUnavailableError,
)
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_client import (  # noqa: E501
    IDEMPOTENCY_HEADER,
    MercadoPagoClient,
    MercadoPagoNotFoundError,
    build_mercado_pago_http_client,
)

_TOKEN = "APP_USR-1234567890-secret-token"
_BODY_SECRET = "payer-email@example.com"

Handler = Callable[[httpx.Request], httpx.Response]


def _client(handler: Handler) -> MercadoPagoClient:
    http = build_mercado_pago_http_client(
        timeout_seconds=1,
        connect_timeout_seconds=1,
        transport=httpx.MockTransport(handler),
    )
    return MercadoPagoClient(http, access_token=_TOKEN)


def _status(status: int) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"message": f"detalle con {_BODY_SECRET}"})

    return handler


def _raising(error: Exception) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        raise error

    return handler


def _assert_no_secrets(logs: list[dict[str, object]], error: BaseException | None = None) -> None:
    rendered = repr(logs) + (str(error) if error is not None else "")
    assert _TOKEN not in rendered
    assert _BODY_SECRET not in rendered


async def test_sends_bearer_token_and_idempotency_key() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"id": "pref-1"})

    body = await _client(handler).request(
        "POST", "/checkout/preferences", operation="create", json={"a": 1}, idempotency_key="k-1"
    )

    assert body == {"id": "pref-1"}
    request = seen[0]
    assert request.url == "https://api.mercadopago.com/checkout/preferences"
    assert request.headers["Authorization"] == f"Bearer {_TOKEN}"
    assert request.headers[IDEMPOTENCY_HEADER] == "k-1"


async def test_idempotency_key_is_omitted_when_not_given() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    await _client(handler).request("GET", "/v1/payments/1", operation="get")
    assert IDEMPOTENCY_HEADER not in seen[0].headers


def test_http_client_has_finite_timeouts_and_no_redirects() -> None:
    http = build_mercado_pago_http_client(
        base_url="https://api.mercadopago.com/", timeout_seconds=7, connect_timeout_seconds=2
    )
    assert http.timeout == httpx.Timeout(7, connect=2)
    assert http.follow_redirects is False
    assert str(http.base_url) == "https://api.mercadopago.com"


def test_blank_token_is_rejected() -> None:
    with pytest.raises(ValueError, match="token"):
        MercadoPagoClient(httpx.AsyncClient(), access_token="  ")


@pytest.mark.parametrize("status", [500, 502, 503, 504, 408, 429])
async def test_server_errors_and_throttling_are_transient(status: int) -> None:
    with capture_logs() as logs, pytest.raises(PaymentGatewayUnavailableError) as raised:
        await _client(_status(status)).request("GET", "/v1/payments/1", operation="get_payment")

    assert str(status) in str(raised.value)
    assert logs == [
        {
            "event": "mercado_pago_request_failed",
            "operation": "get_payment",
            "status": status,
            "log_level": "warning",
        }
    ]
    _assert_no_secrets(logs, raised.value)


@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectTimeout("timed out"),
        httpx.ConnectError(f"fallo con {_TOKEN}"),
    ],
)
async def test_timeouts_and_network_errors_are_transient(error: Exception) -> None:
    with capture_logs() as logs, pytest.raises(PaymentGatewayUnavailableError) as raised:
        await _client(_raising(error)).request("GET", "/v1/payments/1", operation="get_payment")

    assert raised.value.__cause__ is None
    assert logs[0]["event"] == "mercado_pago_request_failed"
    assert logs[0]["error_type"] == type(error).__name__
    _assert_no_secrets(logs, raised.value)


@pytest.mark.parametrize("status", [400, 422])
async def test_client_errors_are_rejections(status: int) -> None:
    with capture_logs() as logs, pytest.raises(PaymentGatewayRejectedError) as raised:
        await _client(_status(status)).request("POST", "/x", operation="create_preference")

    assert logs[0]["event"] == "mercado_pago_request_rejected"
    assert logs[0]["log_level"] == "warning"
    _assert_no_secrets(logs, raised.value)


@pytest.mark.parametrize("status", [401, 403])
async def test_auth_rejections_are_logged_as_errors(status: int) -> None:
    with capture_logs() as logs, pytest.raises(PaymentGatewayRejectedError) as raised:
        await _client(_status(status)).request("GET", "/x", operation="get_payment")

    assert logs == [
        {
            "event": "mercado_pago_auth_rejected",
            "operation": "get_payment",
            "status": status,
            "log_level": "error",
        }
    ]
    _assert_no_secrets(logs, raised.value)


async def test_not_found_is_reported_to_the_adapter() -> None:
    with capture_logs() as logs, pytest.raises(MercadoPagoNotFoundError):
        await _client(_status(404)).request("GET", "/v1/payments/1", operation="get_payment")
    assert logs == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, text="<html>no es json</html>"),
        httpx.Response(200, json=["no", "es", "objeto"]),
        httpx.Response(200, json={"otra": "clave"}),
    ],
)
async def test_unexpected_bodies_are_transient(response: httpx.Response) -> None:
    with capture_logs() as logs, pytest.raises(PaymentGatewayUnavailableError):
        await _client(lambda _: response).request(
            "GET", "/x", operation="get_payment", required_keys=("id",)
        )
    assert logs[0]["event"] == "mercado_pago_unexpected_response"
    assert logs[0]["log_level"] == "error"
