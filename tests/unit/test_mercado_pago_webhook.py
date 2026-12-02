"""POST /api/v1/webhooks/mercado-pago: firma, tipo, deduplicación, encolado y fallas, sin JWT."""

import hashlib
import hmac
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr
from structlog.testing import capture_logs

from app.application.use_cases.payment.receive_mercado_pago_notification import (
    NOTIFICATION_DEDUP_TTL_SECONDS,
    ReceiveMercadoPagoNotification,
)
from app.core.config import Settings, get_settings
from app.infrastructure.di import containers
from app.main import create_app
from tests.application.gateway_event_support import InMemoryDedup

PATH = "/api/v1/webhooks/mercado-pago"
SECRET = "clave-secreta-de-prueba"
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
TS = str(int(NOW.timestamp()))
PAYMENT_ID = "123456789"
REQUEST_ID = "bb56a2f1-6aae-46ac-982e-9dcd3581d08e"
PAYER_EMAIL = "cliente-secreto@example.com"
BODY = json.dumps(
    {
        "action": "payment.updated",
        "api_version": "v1",
        "data": {"id": PAYMENT_ID},
        "type": "payment",
        "user_id": 1234,
        "payer": {"email": PAYER_EMAIL},
    }
).encode()


class FixedClock:
    def utcnow(self) -> datetime:
        return NOW


class RecordingPaymentQueue:
    def __init__(self, *, fail: bool = False) -> None:
        self.jobs: list[str] = []
        self.fail = fail

    async def enqueue(self, mp_payment_id: str) -> None:
        if self.fail:
            raise ConnectionError("redis caído")
        self.jobs.append(mp_payment_id)


@dataclass
class Harness:
    app: FastAPI
    dedup: InMemoryDedup
    queue: RecordingPaymentQueue


def make_harness(
    *,
    secret: str = SECRET,
    dedup: InMemoryDedup | None = None,
    queue: RecordingPaymentQueue | None = None,
) -> Harness:
    dedup = dedup or InMemoryDedup()
    queue = queue or RecordingPaymentQueue()
    app = create_app()
    settings = Settings(secret_key="s" * 40, mercadopago_webhook_secret=SecretStr(secret))
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[containers.get_clock_port] = FixedClock
    use_case = ReceiveMercadoPagoNotification(dedup, queue)
    app.dependency_overrides[containers.get_receive_mercado_pago_notification_use_case] = lambda: (
        use_case
    )
    return Harness(app, dedup, queue)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SECRET_KEY", "s" * 40)
    from app.infrastructure.adapters.primary.web.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture
def harness() -> Harness:
    return make_harness()


def signature(
    data_id: str = PAYMENT_ID, request_id: str | None = REQUEST_ID, *, ts: str = TS
) -> str:
    manifest = f"id:{data_id};" + (f"request-id:{request_id};" if request_id else "") + f"ts:{ts};"
    digest = hmac.new(SECRET.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return f"ts={ts},v1={digest}"


def headers(
    *, request_id: str | None = REQUEST_ID, data_id: str = PAYMENT_ID, sign: str | None = None
) -> dict[str, str]:
    result = {
        "Content-Type": "application/json",
        "x-signature": sign if sign is not None else signature(data_id, request_id),
    }
    if request_id is not None:
        result["x-request-id"] = request_id
    return result


async def post(
    harness: Harness,
    *,
    params: dict[str, str] | None = None,
    body: bytes = BODY,
    extra_headers: dict[str, str] | None = None,
) -> httpx.Response:
    query = {"data.id": PAYMENT_ID, "type": "payment"} if params is None else params
    transport = httpx.ASGITransport(app=harness.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            PATH, params=query, content=body, headers=extra_headers or headers()
        )


def _assert_no_secrets(logs: list[dict[str, Any]]) -> None:
    rendered = repr(logs)
    assert PAYER_EMAIL not in rendered and SECRET not in rendered
    assert "v1=" not in rendered and signature() not in rendered
    assert "payment.updated" not in rendered


async def test_a_signed_payment_notification_is_queued(harness: Harness) -> None:
    with capture_logs() as logs:
        response = await post(harness)

    assert response.status_code == 200
    assert response.json() == {"status": "RECEIVED"}
    assert harness.queue.jobs == [PAYMENT_ID]
    assert harness.dedup.keys == {REQUEST_ID: NOTIFICATION_DEDUP_TTL_SECONDS}
    assert [entry["event"] for entry in logs] == ["mercado_pago_notification_received"]
    _assert_no_secrets(logs)


async def test_no_jwt_is_needed_but_the_rate_limit_applies(harness: Harness) -> None:
    response = await post(harness)
    assert "authorization" not in {key.lower() for key in headers()}
    assert response.headers["x-ratelimit-limit"] == "120"


async def test_without_secret_it_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    harness = make_harness(secret="")
    with capture_logs() as logs:
        response = await post(harness)
    assert response.status_code == 401
    assert response.json()["type"].endswith("invalid-webhook-signature")
    assert harness.queue.jobs == [] and harness.dedup.keys == {}
    assert logs == [
        {
            "event": "mercado_pago_webhook_rejected",
            "reason": "secret_not_configured",
            "log_level": "warning",
        }
    ]


@pytest.mark.parametrize(
    ("extra_headers", "reason"),
    [
        (
            {"x-request-id": REQUEST_ID, "x-signature": signature().replace("v1=", "v1=0")},
            "mismatch",
        ),
        ({"x-request-id": REQUEST_ID}, "missing_header"),
        ({"x-request-id": REQUEST_ID, "x-signature": "firma-rara"}, "malformed_header"),
        ({"x-request-id": "otro", "x-signature": signature()}, "mismatch"),
    ],
)
async def test_invalid_signatures_are_rejected(
    harness: Harness, extra_headers: dict[str, str], reason: str
) -> None:
    with capture_logs() as logs:
        response = await post(harness, extra_headers=extra_headers)
    assert response.status_code == 401
    assert harness.queue.jobs == [] and harness.dedup.keys == {}
    assert logs[0]["reason"] == reason
    _assert_no_secrets(logs)


async def test_a_signature_for_another_payment_is_rejected(harness: Harness) -> None:
    response = await post(harness, params={"data.id": "999", "type": "payment"})
    assert response.status_code == 401
    assert harness.queue.jobs == []


async def test_the_body_is_the_fallback_for_the_id_and_the_type(harness: Harness) -> None:
    response = await post(harness, params={})
    assert response.status_code == 200 and response.json() == {"status": "RECEIVED"}
    assert harness.queue.jobs == [PAYMENT_ID]


@pytest.mark.parametrize("notification_type", ["merchant_order", "subscription_preapproval"])
async def test_other_types_are_acknowledged_and_ignored(
    harness: Harness, notification_type: str
) -> None:
    body = json.dumps({"type": notification_type, "data": {"id": PAYMENT_ID}}).encode()
    with capture_logs() as logs:
        response = await post(
            harness, params={"data.id": PAYMENT_ID, "type": notification_type}, body=body
        )
    assert response.status_code == 200 and response.json() == {"status": "IGNORED"}
    assert harness.queue.jobs == [] and harness.dedup.keys == {}
    assert logs[0] == {
        "event": "mercado_pago_webhook_ignored",
        "reason": "not_a_payment",
        "log_level": "info",
    }


@pytest.mark.parametrize("data_id", ["abc", "12-34", "9" * 33])
async def test_payments_with_an_invalid_id_are_ignored(harness: Harness, data_id: str) -> None:
    response = await post(
        harness,
        params={"data.id": data_id, "type": "payment"},
        body=b"{}",
        extra_headers=headers(data_id=data_id),
    )
    assert response.status_code == 200 and response.json() == {"status": "IGNORED"}
    assert harness.queue.jobs == []


@pytest.mark.parametrize("body", [b"", b"no es json", b"[1,2]", b"\xff\xfe", b"{" * 20_000])
async def test_unreadable_bodies_do_not_break_the_route(harness: Harness, body: bytes) -> None:
    response = await post(harness, body=body)
    assert response.status_code == 200
    assert harness.queue.jobs == [PAYMENT_ID]


async def test_the_same_notification_twice_is_queued_once(harness: Harness) -> None:
    first = await post(harness)
    with capture_logs() as logs:
        again = await post(harness)

    assert (first.status_code, again.status_code) == (200, 200)
    assert again.json() == {"status": "RECEIVED"}
    assert harness.queue.jobs == [PAYMENT_ID]
    assert logs[0]["event"] == "mercado_pago_notification_duplicate"


async def test_a_new_notification_of_the_same_payment_is_queued_again(harness: Harness) -> None:
    await post(harness)
    other = "c0ffee00-0000-4000-8000-000000000002"
    await post(harness, extra_headers=headers(request_id=other))
    assert harness.queue.jobs == [PAYMENT_ID, PAYMENT_ID]


async def test_without_request_id_it_is_queued_without_deduplication(harness: Harness) -> None:
    response = await post(harness, extra_headers=headers(request_id=None))
    assert response.status_code == 200
    assert harness.queue.jobs == [PAYMENT_ID] and harness.dedup.keys == {}


async def test_queue_failure_answers_503_and_releases_the_claim() -> None:
    harness = make_harness(queue=RecordingPaymentQueue(fail=True))
    with capture_logs() as logs:
        response = await post(harness)

    assert response.status_code == 503
    assert response.json()["type"].endswith("event-queue-unavailable")
    assert harness.dedup.keys == {} and harness.dedup.released == [REQUEST_ID]
    assert logs[0]["event"] == "mercado_pago_notification_not_queued"
    assert logs[0]["error_type"] == "ConnectionError"
    _assert_no_secrets(logs)

    harness.queue.fail = False
    retry = await post(harness)
    assert retry.status_code == 200 and harness.queue.jobs == [PAYMENT_ID]


async def test_dedup_failure_answers_503() -> None:
    harness = make_harness(dedup=InMemoryDedup(fail_claim=True))
    response = await post(harness)
    assert response.status_code == 503
    assert harness.queue.jobs == []


async def test_release_failure_is_logged_and_still_answers_503() -> None:
    harness = make_harness(
        dedup=InMemoryDedup(fail_release=True), queue=RecordingPaymentQueue(fail=True)
    )
    with capture_logs() as logs:
        response = await post(harness)
    assert response.status_code == 503
    assert "mercado_pago_notification_release_failed" in [entry["event"] for entry in logs]


async def test_the_route_uses_the_real_container_wiring(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sin overrides del caso de uso: el contenedor arma dedup de Redis y cola de arq."""

    containers.clear_application_caches()
    use_case = containers.get_receive_mercado_pago_notification_use_case()
    assert isinstance(use_case, ReceiveMercadoPagoNotification)
    assert use_case._dedup._prefix == "eventpro:mercadopago:webhook:"  # type: ignore[attr-defined]
    containers.clear_application_caches()


async def test_requests_with_an_invalid_signature_count_for_the_rate_limit(
    harness: Harness,
) -> None:
    """Revisión del PR #64: un emisor sin firma válida no puede saltarse el límite."""

    bad = headers(sign="ts=1,v1=00")
    transport = httpx.ASGITransport(app=harness.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        rejected = [
            await client.post(PATH, params={"data.id": PAYMENT_ID}, content=BODY, headers=bad)
            for _ in range(120)
        ]
        over = await client.post(PATH, params={"data.id": PAYMENT_ID}, content=BODY, headers=bad)
        # El límite también frena después a una notificación firmada desde la misma IP.
        signed = await client.post(
            PATH, params={"data.id": PAYMENT_ID, "type": "payment"}, content=BODY, headers=headers()
        )

    assert {response.status_code for response in rejected} == {401}
    assert over.status_code == 429
    assert over.json()["type"].endswith("rate-limit-exceeded")
    assert signed.status_code == 429
    assert harness.queue.jobs == []
