"""A real HashiCorp Vault (design 5.5). Skipped unless a Vault login exists.

It logs in with the AppRole that scripts/vault_bootstrap.py wrote, issues one short-lived database user,
and then does what the service does with it: it uses the auto-numbering counters the service writes to, reads
the usage ledger, and checks that the ledger cannot be changed. It then revokes the user. It never rewrites
Vault's configuration, so it is safe to run while the demo is up.

Settings:
    QUOTES_TEST_HASHICORP_ADDR  default http://127.0.0.1:8200
    QUOTES_TEST_VAULT_ENV       default demo/out/vault.env (written by the bootstrap)
    QUOTES_TEST_PG_HOST         default 127.0.0.1 (the published PostgreSQL port)
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import psycopg
import pytest

from quotes_api.vault import VaultClient, VaultError

ROOT = Path(__file__).resolve().parents[1]
ADDR = os.environ.get("QUOTES_TEST_HASHICORP_ADDR", "http://127.0.0.1:8200")
LOGIN_FILE = Path(os.environ.get("QUOTES_TEST_VAULT_ENV", str(ROOT / "demo" / "out" / "vault.env")))
PG_HOST = os.environ.get("QUOTES_TEST_PG_HOST", "127.0.0.1")

pytestmark = pytest.mark.skipif(
    not LOGIN_FILE.exists(),
    reason="no Vault login found: run scripts/vault_bootstrap.py first (or set QUOTES_TEST_VAULT_ENV)",
)


def test_the_service_database_user_can_do_what_the_service_does() -> None:
    values = dict(
        line.split("=", 1) for line in LOGIN_FILE.read_text(encoding="utf-8").splitlines() if "=" in line
    )

    async def issue() -> tuple[str, str, str, str]:
        client = VaultClient(ADDR)
        try:
            try:
                info = await client.approle_login(values["VAULT_ROLE_ID"], values["VAULT_SECRET_ID"])
            except VaultError as problem:
                pytest.fail(
                    f"Vault refused the login in {LOGIN_FILE} ({problem}). That login is out of date, "
                    "usually because the Vault container was restarted. Run ./start-local.sh again: "
                    "it configures Vault and writes a new login."
                )
            client.set_token(info.token)
            assert await client.kv_read("kv", "quotes-api/pepper") is not None
            credential = await client.database_credential("quotes-api")
            return credential.username, credential.password, values["DB_NAME"], credential.lease_id
        finally:
            await client.close()

    username, password, database, lease_id = asyncio.run(issue())
    assert username and password
    dsn = f"host={PG_HOST} port=5432 dbname={database} user={username} password={password}"
    with psycopg.connect(dsn) as conn:
        for table in ("audit_events", "org_plan_history", "abuse_events"):
            conn.execute("SELECT nextval(pg_get_serial_sequence(%s, 'id'))", (table,)).fetchone()
        conn.execute("SELECT count(*) FROM usage_events").fetchone()
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute("DELETE FROM usage_events WHERE false")
        conn.rollback()
    asyncio.run(revoke(lease_id))


async def revoke(lease_id: str) -> None:
    client = VaultClient(ADDR)
    try:
        info = await client.approle_login(*_login_pair())
        client.set_token(info.token)
        await client.revoke_lease(lease_id)
    finally:
        await client.close()


def _login_pair() -> tuple[str, str]:
    values = dict(
        line.split("=", 1) for line in LOGIN_FILE.read_text(encoding="utf-8").splitlines() if "=" in line
    )
    return values["VAULT_ROLE_ID"], values["VAULT_SECRET_ID"]
