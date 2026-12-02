"""PaymentLink y la vigencia del link (spec 10, D3, 4.8 y 9.1)."""

from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4

import pytest

from app.domain.entities.payment_link import (
    LIMA,
    MIN_LINK_VALIDITY,
    PaymentLink,
    PaymentLinkStatus,
    payment_link_expiry,
)
from app.domain.exceptions.resource_exceptions import ValidationError

NOW = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)  # 10:00 en Lima


def _link(**changes) -> PaymentLink:
    values: dict = {
        "quote_id": uuid4(),
        "preference_id": "123-abc",
        "checkout_url": "https://www.mercadopago.com.pe/checkout/v1/redirect?pref_id=123-abc",
        "expires_at": NOW + timedelta(hours=24),
    }
    values.update(changes)
    return PaymentLink(**values)


# --- Vigencia (D3) -----------------------------------------------------------------------


def test_expiry_is_the_quote_deadline_when_the_event_is_far() -> None:
    quote_expires_at = NOW + timedelta(hours=24)
    expiry = payment_link_expiry(
        quote_expires_at=quote_expires_at,
        event_date=date(2026, 12, 20),
        event_time=time(16, 0),
        now=NOW,
    )
    assert expiry == quote_expires_at


def test_expiry_is_24_hours_before_the_event_start_in_lima() -> None:
    # Evento el 3/12 a las 09:00 de Lima = 14:00 UTC; el link vence el 2/12 a las 14:00 UTC.
    expiry = payment_link_expiry(
        quote_expires_at=NOW + timedelta(hours=24),
        event_date=date(2026, 12, 3),
        event_time=time(9, 0),
        now=NOW,
    )
    assert expiry == datetime(2026, 12, 2, 14, 0, tzinfo=UTC)
    assert expiry is not None
    assert expiry.astimezone(LIMA).isoformat() == "2026-12-02T09:00:00-05:00"


def test_expiry_handles_an_event_after_midnight_in_lima() -> None:
    # 00:30 del 3/12 en Lima = 05:30 UTC del 3/12; el límite es 05:30 UTC del 2/12.
    expiry = payment_link_expiry(
        quote_expires_at=NOW + timedelta(hours=24),
        event_date=date(2026, 12, 3),
        event_time=time(0, 30),
        now=NOW,
    )
    assert expiry == datetime(2026, 12, 2, 5, 30, tzinfo=UTC)


def test_expiry_is_returned_in_utc_even_if_inputs_use_lima() -> None:
    expiry = payment_link_expiry(
        quote_expires_at=(NOW + timedelta(hours=24)).astimezone(LIMA),
        event_date=date(2026, 12, 20),
        event_time=time(16, 0),
        now=NOW.astimezone(LIMA),
    )
    assert expiry == NOW + timedelta(hours=24)
    assert expiry is not None and expiry.tzinfo is UTC


def test_no_link_when_less_than_one_hour_remains() -> None:
    # Evento el 2/12 a las 10:59 de Lima: el límite queda 59 minutos después de ahora.
    expiry = payment_link_expiry(
        quote_expires_at=NOW + timedelta(hours=24),
        event_date=date(2026, 12, 2),
        event_time=time(10, 59),
        now=NOW,
    )
    assert expiry is None


def test_exactly_one_hour_of_validity_still_creates_the_link() -> None:
    expiry = payment_link_expiry(
        quote_expires_at=NOW + MIN_LINK_VALIDITY,
        event_date=date(2026, 12, 20),
        event_time=time(16, 0),
        now=NOW,
    )
    assert expiry == NOW + MIN_LINK_VALIDITY


def test_no_link_when_the_event_is_within_24_hours() -> None:
    expiry = payment_link_expiry(
        quote_expires_at=NOW + timedelta(hours=24),
        event_date=date(2026, 12, 1),
        event_time=time(20, 0),
        now=NOW,
    )
    assert expiry is None


def test_custom_minimum_validity() -> None:
    expiry = payment_link_expiry(
        quote_expires_at=NOW + timedelta(minutes=30),
        event_date=date(2026, 12, 20),
        event_time=time(16, 0),
        now=NOW,
        min_validity=timedelta(minutes=15),
    )
    assert expiry == NOW + timedelta(minutes=30)


@pytest.mark.parametrize("minimum", [timedelta(0), timedelta(minutes=-1)])
def test_minimum_validity_must_be_positive(minimum: timedelta) -> None:
    with pytest.raises(ValidationError, match="min_validity"):
        payment_link_expiry(
            quote_expires_at=NOW + timedelta(hours=24),
            event_date=date(2026, 12, 20),
            event_time=time(16, 0),
            now=NOW,
            min_validity=minimum,
        )


@pytest.mark.parametrize("naive", ["quote_expires_at", "now"])
def test_expiry_requires_aware_instants(naive: str) -> None:
    values: dict = {
        "quote_expires_at": NOW + timedelta(hours=24),
        "event_date": date(2026, 12, 20),
        "event_time": time(16, 0),
        "now": NOW,
    }
    values[naive] = values[naive].replace(tzinfo=None)
    with pytest.raises(ValidationError, match=naive):
        payment_link_expiry(**values)


# --- Entidad -----------------------------------------------------------------------------


def test_new_link_is_active_until_it_expires() -> None:
    link = _link()
    assert link.status is PaymentLinkStatus.ACTIVE
    assert link.voided_at is None
    assert link.is_active_at(NOW)
    assert link.is_active_at(link.expires_at - timedelta(seconds=1))
    assert not link.is_active_at(link.expires_at)


def test_void_deactivates_the_link_and_is_idempotent() -> None:
    link = _link()
    link.void(NOW)
    assert link.status is PaymentLinkStatus.VOIDED
    assert link.voided_at == NOW
    assert not link.is_active_at(NOW)
    link.void(NOW + timedelta(minutes=5))
    assert link.voided_at == NOW


def test_approval_is_accepted_up_to_the_link_expiry() -> None:
    link = _link()
    assert link.accepts_approval_at(link.expires_at)
    assert link.accepts_approval_at(NOW)
    assert not link.accepts_approval_at(link.expires_at + timedelta(seconds=1))


def test_a_voided_link_still_accepts_an_approval_made_in_time() -> None:
    """4.4: el pago que llegó en la carrera se acepta y lo resuelve la revalidación de cupo."""

    link = _link()
    link.void(NOW)
    assert link.accepts_approval_at(NOW + timedelta(minutes=1))


def test_instants_are_normalised_to_utc() -> None:
    link = _link(expires_at=(NOW + timedelta(hours=2)).astimezone(LIMA))
    assert link.expires_at.tzinfo is UTC
    assert link.expires_at == NOW + timedelta(hours=2)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"preference_id": ""}, "preference_id"),
        ({"preference_id": "  "}, "preference_id"),
        ({"checkout_url": "http://insecure.example/pay"}, "HTTPS"),
        ({"expires_at": datetime(2026, 12, 2, 10, 0)}, "expires_at"),
        ({"created_at": datetime(2026, 12, 1, 10, 0)}, "created_at"),
        ({"quote_id": "not-a-uuid"}, "quote_id"),
        ({"status": PaymentLinkStatus.VOIDED}, "voided_at"),
        ({"voided_at": NOW}, "voided_at"),
        ({"status": PaymentLinkStatus.VOIDED, "voided_at": datetime(2026, 12, 1)}, "voided_at"),
    ],
)
def test_invalid_links_are_rejected(changes: dict, message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        _link(**changes)


def test_voided_link_can_be_rebuilt() -> None:
    link = _link(status=PaymentLinkStatus.VOIDED, voided_at=NOW)
    assert link.status is PaymentLinkStatus.VOIDED


def test_approval_and_activity_require_aware_instants() -> None:
    link = _link()
    with pytest.raises(ValidationError, match="date_approved"):
        link.accepts_approval_at(datetime(2026, 12, 1, 10, 0))
    with pytest.raises(ValidationError, match="now"):
        link.is_active_at(datetime(2026, 12, 1, 10, 0))
