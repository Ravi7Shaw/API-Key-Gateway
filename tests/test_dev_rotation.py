"""The development-only fast rotation switch: it must never be on in production (design 9.1, 15)."""

from __future__ import annotations

import pytest

from quotes_api.config import ConfigError, load_settings

VAULT = {"VAULT_ROLE_ID": "r", "VAULT_SECRET_ID": "s"}
DEVELOPMENT = {**VAULT, "QUOTES_ENV": "development"}
PRODUCTION = {**VAULT, "QUOTES_ENV": "production"}


def test_fast_rotation_is_off_unless_asked_for() -> None:
    assert load_settings(DEVELOPMENT).dev_rotation_seconds == 0


def test_fast_rotation_is_refused_in_production_even_when_asked_for() -> None:
    with pytest.raises(ConfigError, match="local development only"):
        load_settings({**PRODUCTION, "QUOTES_DEV_ROTATION_SECONDS": "15"})


def test_fast_rotation_is_limited_to_five_to_three_hundred_seconds() -> None:
    with pytest.raises(ConfigError, match="between 5 and 300"):
        load_settings({**DEVELOPMENT, "QUOTES_DEV_ROTATION_SECONDS": "3"})
    with pytest.raises(ConfigError, match="between 5 and 300"):
        load_settings({**DEVELOPMENT, "QUOTES_DEV_ROTATION_SECONDS": "301"})
    assert load_settings({**DEVELOPMENT, "QUOTES_DEV_ROTATION_SECONDS": "15"}).dev_rotation_seconds == 15
