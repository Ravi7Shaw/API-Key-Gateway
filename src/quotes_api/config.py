"""Runtime configuration. Secrets are not configured here: they come from Vault (design section 5.5)."""

from __future__ import annotations

import os
from dataclasses import dataclass

VALID_ENVIRONMENTS = ("development", "test", "production")


class ConfigError(RuntimeError):
    """Raised when the configuration is incomplete or unsafe for the chosen environment."""


@dataclass(frozen=True)
class VaultSettings:
    addr: str
    role_id: str
    secret_id: str
    kv_mount: str = "kv"
    pepper_path: str = "quotes-api/pepper"
    operators_path: str = "quotes-api/operators"
    db_role: str = "quotes-api"
    refresh_seconds: float = 300.0
    promote_seconds: float = 900.0
    retirement_seconds: float = 3600.0


@dataclass(frozen=True)
class Settings:
    environment: str
    redis_url: str
    database_host: str
    database_port: int
    database_name: str
    vault: VaultSettings
    key_overlap_seconds: int
    ticket_ttl_seconds: int
    usage_push_interval_seconds: float
    bench_baseline: bool
    fake_rows: int

    @property
    def test_clock_allowed(self) -> bool:
        """Only test runs may override the admission clock (design 7.3)."""
        return self.environment == "test"


def load_settings(env: dict[str, str] | None = None) -> Settings:
    source = dict(os.environ if env is None else env)
    environment = source.get("QUOTES_ENV", "development")
    if environment not in VALID_ENVIRONMENTS:
        raise ConfigError(f"QUOTES_ENV must be one of {VALID_ENVIRONMENTS}")

    role_id = source.get("VAULT_ROLE_ID", "")
    secret_id = source.get("VAULT_SECRET_ID", "")
    if not role_id or not secret_id:
        raise ConfigError(
            "VAULT_ROLE_ID and VAULT_SECRET_ID are required; the service reads its secrets from Vault"
        )

    bench_baseline = source.get("QUOTES_BENCH_BASELINE", "0") == "1"
    if bench_baseline and environment == "production":
        raise ConfigError("the benchmark baseline route must not be enabled in production")

    vault = VaultSettings(
        addr=source.get("QUOTES_VAULT_ADDR", "http://127.0.0.1:8200"),
        role_id=role_id,
        secret_id=secret_id,
        refresh_seconds=float(source.get("QUOTES_VAULT_REFRESH_SECONDS", "300")),
        promote_seconds=float(source.get("QUOTES_VAULT_PROMOTE_SECONDS", "900")),
        retirement_seconds=float(source.get("QUOTES_VAULT_RETIREMENT_SECONDS", "3600")),
    )
    fake_default = "0" if environment == "production" else "100"
    fake_rows = int(source.get("QUOTES_FAKE_ROWS", fake_default))
    if fake_rows < 0:
        raise ConfigError("QUOTES_FAKE_ROWS must not be negative")
    if fake_rows > 0 and environment == "production":
        raise ConfigError("demonstration customers must not be created in production")

    return Settings(
        environment=environment,
        redis_url=source.get("REDIS_URL", "redis://localhost:6379/0"),
        database_host=source.get("QUOTES_DB_HOST", "localhost"),
        database_port=int(source.get("QUOTES_DB_PORT", "5432")),
        database_name=source.get("QUOTES_DB_NAME", "quotes"),
        vault=vault,
        key_overlap_seconds=max(600, int(source.get("QUOTES_KEY_OVERLAP_SECONDS", "600"))),
        ticket_ttl_seconds=60,
        usage_push_interval_seconds=float(source.get("QUOTES_USAGE_PUSH_INTERVAL", "1.0")),
        bench_baseline=bench_baseline,
        fake_rows=fake_rows,
    )
