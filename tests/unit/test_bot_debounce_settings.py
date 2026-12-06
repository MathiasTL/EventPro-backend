"""Ajustes de la agrupación de mensajes del bot: valores por defecto y validación."""

import pytest
from pydantic import ValidationError

from app.core.config import Settings


def _settings(**overrides: object) -> Settings:
    return Settings(secret_key="s" * 40, **overrides)  # type: ignore[arg-type]


def test_defaults_are_a_four_second_window_with_a_twelve_second_cap() -> None:
    settings = _settings()

    assert settings.bot_debounce_seconds == 4
    assert settings.bot_debounce_max_seconds == 12


def test_the_window_can_be_configured_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("BOT_DEBOUNCE_SECONDS", "2.5")
    monkeypatch.setenv("BOT_DEBOUNCE_MAX_SECONDS", "8")

    settings = _settings()

    assert (settings.bot_debounce_seconds, settings.bot_debounce_max_seconds) == (2.5, 8)


@pytest.mark.parametrize("name", ["bot_debounce_seconds", "bot_debounce_max_seconds"])
@pytest.mark.parametrize("value", [0, -1])
def test_both_values_must_be_positive(name: str, value: int) -> None:
    with pytest.raises(ValidationError):
        _settings(**{name: value})


def test_the_cap_cannot_be_shorter_than_the_window() -> None:
    with pytest.raises(ValidationError, match="BOT_DEBOUNCE_MAX_SECONDS"):
        _settings(bot_debounce_seconds=10, bot_debounce_max_seconds=5)


def test_a_cap_equal_to_the_window_is_valid() -> None:
    assert (
        _settings(bot_debounce_seconds=5, bot_debounce_max_seconds=5).bot_debounce_max_seconds == 5
    )
