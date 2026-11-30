"""Firma x-signature de las notificaciones de Mercado Pago (función pura)."""

import hashlib
import hmac
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.infrastructure.adapters.primary.webhooks.mercado_pago_signature import (
    SignatureCheck,
    parse_signature_header,
    signature_manifest,
    timestamp_seconds,
    verify_mercado_pago_signature,
)

SECRET = "clave-secreta-de-notificaciones"
NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
TS = str(int(NOW.timestamp()))
REQUEST_ID = "bb56a2f1-6aae-46ac-982e-9dcd3581d08e"
DATA_ID = "123456789"


def _v1(manifest: str, secret: str = SECRET) -> str:
    return hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()


def _header(*, ts: str = TS, data_id: str = DATA_ID, request_id: str | None = REQUEST_ID) -> str:
    manifest = f"id:{data_id};"
    if request_id:
        manifest += f"request-id:{request_id};"
    return f"ts={ts},v1={_v1(manifest + f'ts:{ts};')}"


def _check(
    header: str | None,
    *,
    data_id: str | None = DATA_ID,
    request_id: str | None = REQUEST_ID,
    secret: str = SECRET,
    now: datetime = NOW,
) -> SignatureCheck:
    return verify_mercado_pago_signature(secret, header, request_id, data_id, now)


def test_a_valid_signature_is_accepted() -> None:
    assert _check(_header()) is SignatureCheck.VALID


def test_the_manifest_follows_mercado_pago() -> None:
    assert signature_manifest(DATA_ID, REQUEST_ID, TS) == (
        f"id:{DATA_ID};request-id:{REQUEST_ID};ts:{TS};"
    )


@pytest.mark.parametrize(
    "header",
    [
        lambda h: h,
        lambda h: " , ".join(reversed(h.split(","))),  # otro orden y espacios
        lambda h: h.replace("=", " = ").replace(",", " ,  "),
        lambda h: h.upper().replace("TS=", "ts=").replace("V1=", "v1="),  # hex en mayúsculas
        lambda h: h + ",",  # coma final
    ],
)
def test_header_variants_are_parsed(header: Callable[[str], str]) -> None:
    assert _check(header(_header())) is SignatureCheck.VALID


def test_an_altered_signature_is_rejected() -> None:
    header = _header()
    tampered = header[:-1] + ("0" if header[-1] != "0" else "1")
    assert _check(tampered) is SignatureCheck.MISMATCH


@pytest.mark.parametrize(
    "changes",
    [
        {"data_id": "987654321"},  # otro pago con la firma de este
        {"request_id": "otro-request-id"},
        {"secret": "otra-clave"},
    ],
)
def test_signature_is_bound_to_id_request_and_secret(changes: dict) -> None:
    assert _check(_header(), **changes) is SignatureCheck.MISMATCH


def test_a_different_timestamp_in_the_header_breaks_the_signature() -> None:
    header = _header().replace(f"ts={TS}", f"ts={int(TS) + 1}")
    assert _check(header) is SignatureCheck.MISMATCH


@pytest.mark.parametrize("offset", [timedelta(minutes=5, seconds=1), timedelta(minutes=-6)])
def test_notifications_outside_the_window_are_rejected(offset: timedelta) -> None:
    ts = str(int((NOW + offset).timestamp()))
    assert _check(_header(ts=ts)) is SignatureCheck.STALE_TIMESTAMP


@pytest.mark.parametrize("offset", [timedelta(minutes=5), timedelta(minutes=-4, seconds=59)])
def test_notifications_inside_the_window_are_accepted(offset: timedelta) -> None:
    ts = str(int((NOW + offset).timestamp()))
    assert _check(_header(ts=ts)) is SignatureCheck.VALID


def test_timestamps_in_milliseconds_are_understood() -> None:
    ts_ms = str(int(NOW.timestamp() * 1000) - 30_000)
    assert timestamp_seconds(ts_ms) == NOW.timestamp() - 30
    assert _check(_header(ts=ts_ms)) is SignatureCheck.VALID
    stale_ms = str(int((NOW - timedelta(minutes=10)).timestamp() * 1000))
    assert _check(_header(ts=stale_ms)) is SignatureCheck.STALE_TIMESTAMP


@pytest.mark.parametrize("header", [None, "", "   "])
def test_a_missing_header_is_rejected(header: str | None) -> None:
    assert _check(header) is SignatureCheck.MISSING_HEADER


@pytest.mark.parametrize(
    "header",
    [
        "v1=abc",
        f"ts={TS}",
        f"ts={TS};v1=abc",
        "basura",
        f"ts={TS},v1=",
        f"ts={TS},ts={TS},v1=abc",
        f"ts={TS},=abc,v1=abc",
    ],
)
def test_malformed_headers_are_rejected(header: str) -> None:
    assert _check(header) is SignatureCheck.MALFORMED_HEADER


@pytest.mark.parametrize("ts", ["abc", "12.5", "-100", "１２３"])
def test_non_numeric_timestamps_are_rejected(ts: str) -> None:
    assert _check(f"ts={ts},v1=abc") is SignatureCheck.BAD_TIMESTAMP


@pytest.mark.parametrize("secret", ["", None])
def test_without_secret_everything_is_rejected(secret: str | None) -> None:
    assert _check(_header(), secret=secret or "") is SignatureCheck.SECRET_NOT_CONFIGURED


def test_alphanumeric_ids_are_signed_in_lower_case() -> None:
    header = _header(data_id="abc123xyz")  # Mercado Pago firma el id ya en minúsculas
    assert _check(header, data_id="ABC123Xyz") is SignatureCheck.VALID
    assert signature_manifest("ABC123Xyz", None, TS) == f"id:abc123xyz;ts:{TS};"


def test_non_alphanumeric_ids_keep_their_case() -> None:
    assert signature_manifest("AB-12", None, TS) == f"id:AB-12;ts:{TS};"


@pytest.mark.parametrize("request_id", [None, "", "  "])
def test_without_request_id_that_part_is_left_out(request_id: str | None) -> None:
    header = _header(request_id=None)
    assert _check(header, request_id=request_id) is SignatureCheck.VALID
    assert signature_manifest(DATA_ID, None, TS) == f"id:{DATA_ID};ts:{TS};"


def test_without_data_id_that_part_is_left_out() -> None:
    manifest = f"request-id:{REQUEST_ID};ts:{TS};"
    assert signature_manifest(None, REQUEST_ID, TS) == manifest
    assert _check(f"ts={TS},v1={_v1(manifest)}", data_id=None) is SignatureCheck.VALID


def test_parse_returns_lowercase_keys() -> None:
    assert parse_signature_header(" TS = 1 , V1 = ab ") == {"ts": "1", "v1": "ab"}


def test_non_ascii_signatures_do_not_crash() -> None:
    assert _check(f"ts={TS},v1=ñandú") is SignatureCheck.MISMATCH
