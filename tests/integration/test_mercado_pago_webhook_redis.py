"""Webhook de Mercado Pago sobre Redis real (Testcontainers): deduplicación y cola de arq.

Sin Mercado Pago: la firma se calcula con la clave de prueba y el trabajo solo se encola.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from uuid import uuid4

import httpx
import pytest
from arq.jobs import Job
from fastapi import FastAPI
from pydantic import SecretStr

from app.application.use_cases.payment.receive_mercado_pago_notification import (
    NOTIFICATION_DEDUP_TTL_SECONDS,
)
from app.core.config import Settings, get_settings
from app.infrastructure.adapters.secondary.cache.redis_event_dedup_adapter import (
    KEY_PREFIX,
    MERCADO_PAGO_KEY_PREFIX,
    RedisEventDedupAdapter,
)
from app.infrastructure.adapters.secondary.queue.arq_payment_notification_queue import (
    PROCESS_MERCADO_PAGO_PAYMENT_JOB,
)
from app.infrastructure.di.containers import get_arq_pool, get_redis_client
from app.main import create_app

pytestmark = pytest.mark.integration

PATH = "/api/v1/webhooks/mercado-pago"
SECRET = "clave-de-integracion"
ARQ_QUEUE = "arq:queue"


def _payment_id() -> str:
    return str(uuid4().int % 10**12)


def _headers(payment_id: str, request_id: str) -> dict[str, str]:
    ts = str(int(time.time()))
    manifest = f"id:{payment_id};request-id:{request_id};ts:{ts};"
    digest = hmac.new(SECRET.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "x-signature": f"ts={ts},v1={digest}",
        "x-request-id": request_id,
    }


@pytest.fixture
def webhook_app(infra: None) -> Iterator[FastAPI]:
    app = create_app()
    settings = Settings(secret_key="s" * 40, mercadopago_webhook_secret=SecretStr(SECRET))
    app.dependency_overrides[get_settings] = lambda: settings
    yield app


@pytest.fixture
async def clean_queue(infra: None) -> None:
    redis = get_redis_client()
    await redis.delete(ARQ_QUEUE)
    for key in await redis.keys("arq:job:mp:*"):
        await redis.delete(key)


async def _post(app: FastAPI, payment_id: str, request_id: str) -> httpx.Response:
    body = json.dumps({"type": "payment", "data": {"id": payment_id}}).encode()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            PATH,
            params={"data.id": payment_id, "type": "payment"},
            content=body,
            headers=_headers(payment_id, request_id),
        )


@pytest.mark.usefixtures("clean_queue")
async def test_a_signed_notification_stores_the_key_and_queues_the_job(webhook_app) -> None:
    payment_id, request_id = _payment_id(), str(uuid4())

    response = await _post(webhook_app, payment_id, request_id)

    redis = get_redis_client()
    assert response.status_code == 200 and response.json() == {"status": "RECEIVED"}
    ttl = await redis.ttl(f"{MERCADO_PAGO_KEY_PREFIX}{request_id}")
    assert NOTIFICATION_DEDUP_TTL_SECONDS - 10 <= ttl <= NOTIFICATION_DEDUP_TTL_SECONDS
    # La clave de Chatwoot no se toca: cada webhook tiene su espacio.
    assert await redis.exists(f"{KEY_PREFIX}{request_id}") == 0
    queued = await redis.zrange(ARQ_QUEUE, 0, -1)
    assert queued == [f"mp:{payment_id}".encode()]
    info = await Job(f"mp:{payment_id}", get_arq_pool()).info()
    assert info is not None
    assert info.function == PROCESS_MERCADO_PAGO_PAYMENT_JOB
    assert info.args == (payment_id,)


@pytest.mark.usefixtures("clean_queue")
async def test_the_same_notification_again_adds_no_job(webhook_app) -> None:
    payment_id, request_id = _payment_id(), str(uuid4())
    await _post(webhook_app, payment_id, request_id)

    again = await _post(webhook_app, payment_id, request_id)

    assert again.status_code == 200
    assert await get_redis_client().zcard(ARQ_QUEUE) == 1


@pytest.mark.usefixtures("clean_queue")
async def test_two_notifications_of_a_queued_payment_keep_one_job(webhook_app) -> None:
    """Dos avisos distintos del mismo pago en cola: el ``_job_id`` deja un solo trabajo."""

    payment_id = _payment_id()
    await _post(webhook_app, payment_id, str(uuid4()))
    await _post(webhook_app, payment_id, str(uuid4()))

    assert await get_redis_client().zcard(ARQ_QUEUE) == 1


@pytest.mark.usefixtures("clean_queue")
async def test_simultaneous_requests_with_one_request_id_queue_exactly_one_job(
    webhook_app,
) -> None:
    payment_id, request_id = _payment_id(), str(uuid4())

    responses = await asyncio.gather(
        *(_post(webhook_app, payment_id, request_id) for _ in range(8))
    )

    assert [response.status_code for response in responses] == [200] * 8
    assert await get_redis_client().zcard(ARQ_QUEUE) == 1


@pytest.mark.usefixtures("clean_queue")
async def test_a_bad_signature_touches_neither_the_key_nor_the_queue(webhook_app) -> None:
    payment_id, request_id = _payment_id(), str(uuid4())
    headers = _headers(payment_id, request_id)
    # Cambia siempre el último dígito (si ya era "0", reemplazarlo por "0" dejaba la firma válida).
    last = headers["x-signature"][-1]
    headers["x-signature"] = headers["x-signature"][:-1] + ("1" if last == "0" else "0")
    transport = httpx.ASGITransport(app=webhook_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            PATH, params={"data.id": payment_id, "type": "payment"}, headers=headers
        )

    redis = get_redis_client()
    assert response.status_code == 401
    assert await redis.exists(f"{MERCADO_PAGO_KEY_PREFIX}{request_id}") == 0
    assert await redis.zcard(ARQ_QUEUE) == 0


async def test_dedup_prefixes_do_not_collide(infra: None) -> None:
    shared_id = f"shared-{uuid4()}"
    chatwoot = RedisEventDedupAdapter(get_redis_client())
    mercado_pago = RedisEventDedupAdapter(get_redis_client(), key_prefix=MERCADO_PAGO_KEY_PREFIX)

    assert await chatwoot.claim(shared_id, ttl_seconds=60) is True
    assert await mercado_pago.claim(shared_id, ttl_seconds=60) is True
    await mercado_pago.release(shared_id)
    assert await get_redis_client().exists(f"{KEY_PREFIX}{shared_id}") == 1
