"""Configuración MERCADOPAGO_* y cableado de la pasarela de pagos en el contenedor (spec 10)."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from app.core.config import Settings, get_settings
from app.infrastructure.adapters.secondary.external_services.mercado_pago.mercado_pago_adapter import (  # noqa: E501
    MercadoPagoPaymentGatewayAdapter,
)
from app.infrastructure.adapters.secondary.persistence.database import (
    get_engine,
    get_sessionmaker,
)
from app.infrastructure.di import containers

_TOKEN = "APP_USR-test-token-0001"
_SECRET = "webhook-secret-0001"
_NOTIFICATION_URL = "https://eventpro.example.org/api/v1/webhooks/mercado-pago"
_ENV_EXAMPLE = Path(__file__).resolve().parents[2] / ".env.example"
_MP_FIELDS = [name for name in Settings.model_fields if name.startswith("mercadopago_")]


def _clear() -> None:
    for cache in (get_settings, get_engine, get_sessionmaker):
        cache.cache_clear()
    containers.clear_application_caches()


@pytest.fixture(autouse=True)
def _fresh_caches(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("SECRET_KEY", "s" * 40)
    for name in _MP_FIELDS:
        monkeypatch.delenv(name.upper(), raising=False)
    _clear()
    yield
    _clear()


def _settings(**values: object) -> Settings:
    return Settings(_env_file=None, secret_key="s" * 40, **values)  # type: ignore[call-arg]


# --- Settings ------------------------------------------------------------------------------


def test_defaults_leave_mercado_pago_unconfigured() -> None:
    settings = _settings()

    assert settings.mercadopago_enabled is True
    assert settings.mercadopago_configured is False
    assert settings.mercadopago_api_base_url == "https://api.mercadopago.com"
    assert settings.mercadopago_timeout_seconds == 10
    assert settings.mercadopago_connect_timeout_seconds == 3
    assert settings.mercadopago_poll_interval_seconds == 60
    assert settings.mercadopago_expiry_grace_minutes == 5
    assert settings.mercadopago_min_link_minutes == 60


def test_a_token_configures_mercado_pago_and_stays_secret() -> None:
    settings = _settings(mercadopago_access_token=_TOKEN)

    assert settings.mercadopago_configured is True
    assert _TOKEN not in repr(settings)
    assert _TOKEN not in str(settings.model_dump())


@pytest.mark.parametrize("token", ["", "   "])
def test_a_blank_token_keeps_it_unconfigured(token: str) -> None:
    assert _settings(mercadopago_access_token=token).mercadopago_configured is False


def test_the_feature_flag_disables_it_even_with_a_token() -> None:
    settings = _settings(mercadopago_access_token=_TOKEN, mercadopago_enabled=False)
    assert settings.mercadopago_configured is False


def test_the_grace_must_cover_a_poll_interval() -> None:
    with pytest.raises(ValidationError, match="MERCADOPAGO_EXPIRY_GRACE_MINUTES"):
        _settings(mercadopago_poll_interval_seconds=301, mercadopago_expiry_grace_minutes=5)
    settings = _settings(mercadopago_poll_interval_seconds=300, mercadopago_expiry_grace_minutes=5)
    assert settings.mercadopago_poll_interval_seconds == 300


@pytest.mark.parametrize(
    "field",
    [
        "mercadopago_timeout_seconds",
        "mercadopago_connect_timeout_seconds",
        "mercadopago_poll_interval_seconds",
        "mercadopago_expiry_grace_minutes",
        "mercadopago_min_link_minutes",
    ],
)
def test_durations_must_be_positive(field: str) -> None:
    with pytest.raises(ValidationError):
        _settings(**{field: 0})


@pytest.mark.parametrize(
    ("field", "env_name"),
    [
        ("mercadopago_notification_url", "MERCADOPAGO_NOTIFICATION_URL"),
        ("mercadopago_back_url", "MERCADOPAGO_BACK_URL"),
        ("mercadopago_api_base_url", "MERCADOPAGO_API_BASE_URL"),
    ],
)
def test_urls_must_be_https(field: str, env_name: str) -> None:
    with pytest.raises(ValidationError, match=env_name):
        _settings(**{field: "http://eventpro.example.org/x"})


def test_urls_are_normalised() -> None:
    settings = _settings(
        mercadopago_notification_url=f"  {_NOTIFICATION_URL} ",
        mercadopago_api_base_url="https://api.mercadopago.com/",
    )
    assert settings.mercadopago_notification_url == _NOTIFICATION_URL
    assert settings.mercadopago_api_base_url == "https://api.mercadopago.com"


@pytest.mark.parametrize("app_env", ["staging", "production"])
def test_strict_environments_require_the_webhook_with_a_token(app_env: str) -> None:
    strict = {
        "app_env": app_env,
        "chatwoot_base_url": "https://chatwoot.example.org",
        "chatwoot_account_id": 1,
        "chatwoot_inbox_id": 1,
        "chatwoot_bot_token": "bot",
        "chatwoot_agent_token": "agent",
        "chatwoot_webhook_secret": "secret",
    }
    with pytest.raises(ValidationError) as raised:
        _settings(**strict, mercadopago_access_token=_TOKEN)
    message = str(raised.value)
    assert "MERCADOPAGO_NOTIFICATION_URL" in message
    assert "MERCADOPAGO_WEBHOOK_SECRET" in message

    complete = _settings(
        **strict,
        mercadopago_access_token=_TOKEN,
        mercadopago_notification_url=_NOTIFICATION_URL,
        mercadopago_webhook_secret=_SECRET,
    )
    assert complete.mercadopago_configured
    # Sin token, el camino manual basta: no se exige nada más.
    assert not _settings(**strict).mercadopago_configured


def _example_values() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in _ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


@pytest.mark.parametrize("field", _MP_FIELDS)
def test_env_example_documents_every_setting_with_its_default(field: str) -> None:
    example = _example_values()
    assert field.upper() in example, f"{field.upper()} falta en .env.example"
    default = Settings.model_fields[field].default
    raw = example[field.upper()]
    if hasattr(default, "get_secret_value"):
        assert raw == ""
    elif isinstance(default, bool):
        assert raw == str(default).lower()
    elif isinstance(default, int | float):
        assert float(raw) == float(default)
    else:
        assert raw == default


# --- Contenedor ----------------------------------------------------------------------------


def test_without_a_token_there_is_no_gateway_and_a_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with capture_logs() as logs:
        assert containers.get_payment_gateway_port() is None
        assert containers.get_payment_gateway_port() is None

    assert logs == [
        {
            "event": "mercado_pago_disabled",
            "reason": "missing_access_token",
            "log_level": "warning",
        }
    ]
    assert containers.get_mercado_pago_http_client.cache_info().currsize == 0


def test_the_feature_flag_is_reported_as_the_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERCADOPAGO_ACCESS_TOKEN", _TOKEN)
    monkeypatch.setenv("MERCADOPAGO_ENABLED", "false")
    with capture_logs() as logs:
        assert containers.get_payment_gateway_port() is None
    assert logs[0]["reason"] == "feature_off"


def test_with_a_token_the_real_adapter_shares_the_cached_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MERCADOPAGO_ACCESS_TOKEN", _TOKEN)
    monkeypatch.setenv("MERCADOPAGO_NOTIFICATION_URL", _NOTIFICATION_URL)
    monkeypatch.setenv("MERCADOPAGO_TIMEOUT_SECONDS", "7")
    monkeypatch.setenv("MERCADOPAGO_CONNECT_TIMEOUT_SECONDS", "2")

    with capture_logs() as logs:
        port = containers.get_payment_gateway_port()

    assert logs == []
    assert isinstance(port, MercadoPagoPaymentGatewayAdapter)
    assert containers.get_payment_gateway_port() is port
    http = containers.get_mercado_pago_http_client()
    assert port._client._http is http
    assert port._notification_url == _NOTIFICATION_URL
    assert port._back_url is None
    timeout = http.timeout
    assert (timeout.connect, timeout.read) == (2, 7)
    assert str(http.base_url) == "https://api.mercadopago.com"


async def test_shutdown_closes_the_http_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MERCADOPAGO_ACCESS_TOKEN", _TOKEN)
    http = containers.get_mercado_pago_http_client()

    await containers.shutdown_infrastructure()

    assert http.is_closed
    assert containers.get_mercado_pago_http_client.cache_info().currsize == 0
