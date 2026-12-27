"""Límite global del cuerpo: se corta antes de leerlo y sin exigir autenticación."""

from collections.abc import AsyncIterator, Iterator

import pytest
from fastapi import FastAPI, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from httpx import ASGITransport, AsyncClient

from app.infrastructure.adapters.primary.web.body_limit import (
    MAX_REQUEST_BODY_BYTES,
    BodySizeLimitMiddleware,
)
from app.main import create_app

LIMIT = 1024
ORIGIN = "https://panel.example"


def _app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(BodySizeLimitMiddleware, max_bytes=LIMIT)
    app.add_middleware(CORSMiddleware, allow_origins=[ORIGIN])

    @app.post("/json")
    async def _json(payload: dict[str, str]) -> dict[str, int]:
        return {"size": len(payload["value"])}

    @app.post("/file")
    async def _file(file: UploadFile) -> dict[str, int]:
        return {"size": len(await file.read())}

    @app.post("/raw")
    async def _raw(request: Request) -> dict[str, int]:
        return {"size": len(await request.body())}

    return app


@pytest.fixture
def client() -> Iterator[AsyncClient]:
    yield AsyncClient(transport=ASGITransport(app=_app()), base_url="http://test")


FILE_PART = (
    b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n'
    b"Content-Type: application/octet-stream\r\n\r\n"
)


async def _chunks(count: int, size: int = 256, prefix: bytes = b"") -> AsyncIterator[bytes]:
    if prefix:
        yield prefix
    for _ in range(count):
        yield b"x" * size


async def test_body_at_the_limit_is_accepted(client: AsyncClient) -> None:
    response = await client.post("/raw", content=b"x" * LIMIT)

    assert response.status_code == 200
    assert response.json() == {"size": LIMIT}


async def test_declared_length_over_the_limit_is_rejected_as_problem(client: AsyncClient) -> None:
    response = await client.post("/raw", content=b"x" * (LIMIT + 1), headers={"Origin": ORIGIN})

    assert response.status_code == 413
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["access-control-allow-origin"] == ORIGIN
    body = response.json()
    assert body["type"].endswith("/payload-too-large")
    assert body["status"] == 413
    assert body["instance"] == "/raw"


@pytest.mark.parametrize("path", ["/raw", "/json", "/file"])
async def test_undeclared_length_is_counted_while_reading(client: AsyncClient, path: str) -> None:
    prefix = FILE_PART if path == "/file" else b""
    content_type = "multipart/form-data; boundary=b" if path == "/file" else "application/json"
    response = await client.post(
        path, content=_chunks(20, prefix=prefix), headers={"Content-Type": content_type}
    )

    assert response.status_code == 413


async def test_undeclared_length_stops_reading_early() -> None:
    sent = 0

    async def receive() -> dict[str, object]:
        nonlocal sent
        sent += 1
        return {"type": "http.request", "body": b"x" * 256, "more_body": True}

    messages: list[dict[str, object]] = []

    async def send(message: dict[str, object]) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/raw",
        "raw_path": b"/raw",
        "query_string": b"",
        "headers": [],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("test", 1),
        "http_version": "1.1",
        "root_path": "",
    }
    await _app()(scope, receive, send)  # type: ignore[arg-type]

    assert messages[0]["status"] == 413
    assert sent == LIMIT // 256 + 1


async def test_understated_length_does_not_bypass_the_limit(client: AsyncClient) -> None:
    response = await client.post("/raw", content=_chunks(20), headers={"Content-Length": "10"})

    assert response.status_code == 413


async def test_api_rejects_oversized_anonymous_upload_before_authentication() -> None:
    headers = {"Content-Length": str(MAX_REQUEST_BODY_BYTES + 1), "Content-Type": "text/plain"}
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://test") as api:
        response = await api.post("/api/v1/payments/advance", content=b"", headers=headers)

    assert response.status_code == 413
    assert response.headers["x-content-type-options"] == "nosniff"


def test_limit_leaves_room_for_the_largest_allowed_file() -> None:
    assert MAX_REQUEST_BODY_BYTES > 5 * 1024 * 1024 + 64 * 1024
