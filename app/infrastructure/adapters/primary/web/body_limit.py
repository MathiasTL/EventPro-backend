"""Límite global del tamaño del cuerpo de una petición.

FastAPI lee el formulario o el JSON antes de resolver las dependencias, así que sin este límite una
petición anónima puede llenar el disco o la memoria antes de recibir el 401.
"""

from fastapi import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.infrastructure.adapters.primary.web.problem import problem_response

# Archivo más grande permitido (5 MiB) más campos y sobrecarga del multipart.
MAX_REQUEST_BODY_BYTES = 8 * 1024 * 1024


class _BodyTooLargeError(Exception):
    """Interrumpe la lectura del cuerpo en cuanto supera el límite."""


class BodySizeLimitMiddleware:
    """Responde ``413 payload-too-large`` sin leer, o sin seguir leyendo, un cuerpo excesivo.

    Rechaza por ``Content-Length`` y además cuenta los bytes recibidos, porque la cabecera puede
    faltar (``Transfer-Encoding: chunked``).
    """

    def __init__(self, app: ASGIApp, max_bytes: int = MAX_REQUEST_BODY_BYTES) -> None:
        self._app = app
        self._max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        request = Request(scope)
        declared = request.headers.get("content-length", "")
        if declared.isdecimal() and int(declared) > self._max_bytes:
            await self._reject(request, receive, send)
            return

        received = 0
        exceeded = False
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received, exceeded
            if exceeded:
                raise _BodyTooLargeError
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self._max_bytes:
                    exceeded = True
                    raise _BodyTooLargeError
            return message

        async def guarded_send(message: Message) -> None:
            nonlocal response_started
            # FastAPI convierte el corte de la lectura en un 400: se descarta y se envía el 413.
            if exceeded and not response_started:
                return
            response_started = True
            await send(message)

        try:
            await self._app(scope, limited_receive, guarded_send)
        except _BodyTooLargeError:
            if response_started:
                raise
        if exceeded and not response_started:
            await self._reject(request, receive, send)

    async def _reject(self, request: Request, receive: Receive, send: Send) -> None:
        response = problem_response(
            request,
            413,
            "payload-too-large",
            "Petición demasiado grande",
            "El cuerpo de la petición supera el tamaño máximo permitido.",
            headers={"Connection": "close"},
        )
        await response(request.scope, receive, send)
