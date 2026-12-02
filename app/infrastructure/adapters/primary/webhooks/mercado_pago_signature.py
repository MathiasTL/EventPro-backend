"""Verificación de la firma de las notificaciones de Mercado Pago (spec 10, sección 8).

Mercado Pago envía ``x-signature: ts=<instante>,v1=<hex>`` y ``x-request-id``. La firma es el
HMAC-SHA256, con la clave secreta de notificaciones, del manifiesto
``id:{data.id};request-id:{x-request-id};ts:{ts};``. ``data.id`` va en minúsculas si es
alfanumérico, y la parte de un valor ausente se omite del manifiesto.

La función es pura: recibe los valores y un instante, no lee la petición ni el reloj, y lo que
devuelve nunca incluye el secreto ni la firma.
"""

import hashlib
import hmac
from datetime import datetime
from enum import StrEnum

DEFAULT_TOLERANCE_SECONDS = 300
# Un ``ts`` mayor que esto no cabe en segundos razonables (año 5138): son milisegundos.
_MILLISECONDS_THRESHOLD = 10**11


class SignatureCheck(StrEnum):
    """Resultado de la verificación; el valor es lo único que se registra al rechazar."""

    VALID = "valid"
    SECRET_NOT_CONFIGURED = "secret_not_configured"
    MISSING_HEADER = "missing_header"
    MALFORMED_HEADER = "malformed_header"
    BAD_TIMESTAMP = "bad_timestamp"
    STALE_TIMESTAMP = "stale_timestamp"
    MISMATCH = "mismatch"


def parse_signature_header(header: str) -> dict[str, str] | None:
    """``ts=…,v1=…`` en cualquier orden y con espacios; ``None`` si una parte no es ``k=v``."""

    parts: dict[str, str] = {}
    for chunk in header.split(","):
        if not chunk.strip():
            continue
        key, separator, value = chunk.partition("=")
        key, value = key.strip().lower(), value.strip()
        if not separator or not key or not value or key in parts:
            return None
        parts[key] = value
    return parts


def signature_manifest(data_id: str | None, request_id: str | None, ts: str) -> str:
    manifest = ""
    if data_id:
        manifest += f"id:{data_id.lower() if data_id.isalnum() else data_id};"
    if request_id:
        manifest += f"request-id:{request_id};"
    return manifest + f"ts:{ts};"


def timestamp_seconds(ts: str) -> float | None:
    """``ts`` en segundos o milisegundos Unix; ``None`` si no son dígitos ASCII."""

    if not (ts.isascii() and ts.isdigit()):
        return None
    value = int(ts)
    return value / 1000 if value >= _MILLISECONDS_THRESHOLD else float(value)


def verify_mercado_pago_signature(
    secret: str,
    signature_header: str | None,
    request_id: str | None,
    data_id: str | None,
    now: datetime,
    tolerance_seconds: int = DEFAULT_TOLERANCE_SECONDS,
) -> SignatureCheck:
    """Valida firma y antigüedad. Sin secreto configurado rechaza todo (falla cerrada).

    La ventana es simétrica: también se rechazan los instantes futuros fuera de la tolerancia.
    """

    if not secret:
        return SignatureCheck.SECRET_NOT_CONFIGURED
    if not signature_header or not signature_header.strip():
        return SignatureCheck.MISSING_HEADER
    parts = parse_signature_header(signature_header)
    if parts is None or "ts" not in parts or "v1" not in parts:
        return SignatureCheck.MALFORMED_HEADER
    ts, received = parts["ts"], parts["v1"]
    seconds = timestamp_seconds(ts)
    if seconds is None:
        return SignatureCheck.BAD_TIMESTAMP
    if abs(now.timestamp() - seconds) > tolerance_seconds:
        return SignatureCheck.STALE_TIMESTAMP

    manifest = signature_manifest(data_id, (request_id or "").strip() or None, ts)
    expected = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()
    # Se comparan bytes: ``compare_digest`` con ``str`` falla ante caracteres no ASCII.
    if not hmac.compare_digest(received.lower().encode(), expected.encode()):
        return SignatureCheck.MISMATCH
    return SignatureCheck.VALID
