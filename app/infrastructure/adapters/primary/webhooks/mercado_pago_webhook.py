"""Webhook de notificaciones de Mercado Pago: ``POST /webhooks/mercado-pago`` (spec 10, 4.1).

La ruta es pública (el proxy no la bloquea) y no usa JWT: la autenticación es la firma
``x-signature``. Falla cerrada (401) si la clave secreta no está configurada o la firma no es
válida. No confía en el aviso ni lo interpreta más allá del tipo y el id: deduplica por
``x-request-id``, encola el procesamiento del pago y responde. El worker consulta el pago en
Mercado Pago con ``ProcessMercadoPagoPayment``.

Respuestas: 200 ``RECEIVED`` (encolado o duplicado), 200 ``IGNORED`` (otro tipo o sin id de pago
válido), 401 (firma), 429 (límite de solicitudes, que cuenta también las de firma inválida) y 503
(no se pudo encolar: Mercado Pago reintenta). Los logs no llevan el
cuerpo, la firma ni el secreto.
"""

import json
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from app.application.ports.output.clock_port import IClockPort
from app.application.use_cases.payment.receive_mercado_pago_notification import (
    PaymentNotificationNotQueuedError,
    ReceiveMercadoPagoNotification,
)
from app.core.config import Settings, get_settings
from app.core.logging import get_logger
from app.infrastructure.adapters.primary.web.problem import ProblemError
from app.infrastructure.adapters.primary.web.rate_limit import limiter
from app.infrastructure.adapters.primary.webhooks.mercado_pago_signature import (
    SignatureCheck,
    verify_mercado_pago_signature,
)
from app.infrastructure.di import containers

router = APIRouter(prefix="/webhooks", tags=["Webhooks"])

SIGNATURE_HEADER = "x-signature"
REQUEST_ID_HEADER = "x-request-id"
PAYMENT_TYPE = "payment"
# Holgado para los reintentos de Mercado Pago; acota a quien envíe avisos sin firma.
RATE_LIMIT = "120/minute"
# Más que suficiente para un aviso; un cuerpo mayor no se interpreta.
MAX_BODY_BYTES = 16 * 1024
# Los ids de pago de Mercado Pago son numéricos; el largo acota la clave de Redis.
MAX_PAYMENT_ID_LENGTH = 32


@dataclass(frozen=True)
class VerifiedNotification:
    notification_type: str | None
    data_id: str | None
    request_id: str | None


def _body_json(raw_body: bytes) -> dict[str, Any]:
    if not raw_body or len(raw_body) > MAX_BODY_BYTES:
        return {}
    try:
        body = json.loads(raw_body)
    except (ValueError, UnicodeDecodeError):
        return {}
    return body if isinstance(body, dict) else {}


def _text(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, str | int):
        return None
    text = str(value).strip()
    return text or None


async def verified_notification(
    request: Request, settings: Settings, clock: IClockPort
) -> VerifiedNotification:
    """Verifica la firma antes de cualquier otro procesamiento.

    Se llama dentro del endpoint y no como dependencia: FastAPI resuelve las dependencias antes
    de ``@limiter.limit``, así que una firma inválida (401) no contaba para el límite.
    """

    # Los loggers se crean en cada llamada: structlog cachea el primero tras configurarse.
    log = get_logger("mercado_pago_webhook")
    body = _body_json(await request.body())
    data = body.get("data")
    # ``data.id`` llega en la consulta; el cuerpo es el respaldo (firma y cuerpo coinciden).
    data_id = _text(request.query_params.get("data.id")) or _text(
        data.get("id") if isinstance(data, dict) else None
    )
    request_id = _text(request.headers.get(REQUEST_ID_HEADER))
    check = verify_mercado_pago_signature(
        settings.mercadopago_webhook_secret.get_secret_value(),
        request.headers.get(SIGNATURE_HEADER),
        request_id,
        data_id,
        clock.utcnow(),
    )
    if check is not SignatureCheck.VALID:
        log.warning("mercado_pago_webhook_rejected", reason=check.value)
        raise ProblemError(
            401, "invalid-webhook-signature", "No autorizado", "La firma del webhook no es válida."
        )
    notification_type = _text(request.query_params.get("type")) or _text(body.get("type"))
    return VerifiedNotification(notification_type, data_id, request_id)


def _ack(status: Literal["RECEIVED", "IGNORED"]) -> JSONResponse:
    return JSONResponse({"status": status})


@router.post("/mercado-pago")
@limiter.limit(RATE_LIMIT)
async def receive_mercado_pago_notification(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    clock: Annotated[IClockPort, Depends(containers.get_clock_port)],
    use_case: Annotated[
        ReceiveMercadoPagoNotification,
        Depends(containers.get_receive_mercado_pago_notification_use_case),
    ],
) -> JSONResponse:
    # El límite (decorador) ya contó esta solicitud, también si la firma resulta inválida.
    notification = await verified_notification(request, settings, clock)
    log = get_logger("mercado_pago_webhook")
    if notification.notification_type != PAYMENT_TYPE:
        log.info("mercado_pago_webhook_ignored", reason="not_a_payment")
        return _ack("IGNORED")
    payment_id = notification.data_id
    if (
        payment_id is None
        or not (payment_id.isascii() and payment_id.isdigit())
        or len(payment_id) > MAX_PAYMENT_ID_LENGTH
    ):
        log.warning("mercado_pago_webhook_ignored", reason="invalid_payment_id")
        return _ack("IGNORED")
    try:
        queued = await use_case.execute(
            mp_payment_id=payment_id, notification_id=notification.request_id
        )
    except PaymentNotificationNotQueuedError as exc:
        log.error(
            "mercado_pago_notification_not_queued",
            mp_payment_id=payment_id,
            error_type=exc.error_type,
        )
        raise ProblemError(
            503,
            "event-queue-unavailable",
            "Servicio no disponible",
            "No se pudo encolar la notificación; puede reenviarse.",
        ) from exc
    log.info(
        "mercado_pago_notification_received" if queued else "mercado_pago_notification_duplicate",
        mp_payment_id=payment_id,
    )
    return _ack("RECEIVED")
