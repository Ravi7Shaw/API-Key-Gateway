"""Secrets held in Vault (design section 5.5).

Covers start-up, rotation, expiry, leases and the migration credential.
"""

from __future__ import annotations

import asyncio
import hashlib
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from conftest import (
    ADMIN_TOKEN,
    PEPPER_ONE,
    PEPPER_TWO,
    ROOT,
    VAULT_ADDR,
    Cluster,
    _env,
    execute,
    new_key,
    new_org,
    query,
)
from typer.testing import CliRunner

from quotes_api.cli import app
from quotes_api.config import load_settings
from quotes_api.keys import digest, generate_key
from quotes_api.secret_store import SecretManager
from quotes_api.seed import migrator_url
from quotes_api.vault import VaultError
from quotes_api.vault_stub import StubVault

PEPPER_THREE = "test-pepper-three-0a1b2c3d4e5f6071"


def _wait_for(predicate: Callable[[], bool], timeout: float = 15.0, interval: float = 0.25) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def test_an_instance_that_cannot_reach_vault_never_becomes_ready(cluster: Cluster) -> None:
    port = 8104
    env = {**_env(), "QUOTES_VAULT_ADDR": "http://127.0.0.1:9"}
    cluster.start(port, env)
    try:
        assert httpx.get(f"http://127.0.0.1:{port}/healthz").status_code == 200
        ready = httpx.get(f"http://127.0.0.1:{port}/readyz")
        assert ready.status_code == 503
        refused = httpx.get(f"http://127.0.0.1:{port}/v1/quote", headers={"Authorization": "Bearer qk_x"})
        assert refused.status_code == 503 and refused.json()["error"]["code"] == "not_ready"
    finally:
        cluster.kill(port)


@pytest.mark.asyncio
async def test_a_token_without_a_lifetime_is_refused_in_production(vault: StubVault) -> None:
    original = vault.token_ttl
    vault.token_ttl = 0
    try:

        async def refuse_db(_: object) -> None:
            return None

        async def never_retired(_: int) -> bool:
            return False

        settings = load_settings({**_env(), "QUOTES_ENV": "production"})
        manager = SecretManager(settings.vault, "production", refuse_db, never_retired)
        with pytest.raises(VaultError):
            await manager.start()
    finally:
        vault.token_ttl = original


def test_pepper_rotation_promotes_a_new_version_and_upgrades_digests_on_use(
    cluster: Cluster, admin: httpx.Client, vault: StubVault
) -> None:
    org = new_org(admin, "loadtest", "Rotation org")
    old_key = new_key(admin, org, "before rotation")
    old_version = query("SELECT pepper_version FROM api_keys WHERE key_id = %s", old_key["key_id"])[0][0]
    assert old_version == 2, "the newest version present at start-up signs new keys"

    vault.kv["quotes-api/pepper"] = {"1": PEPPER_ONE, "2": PEPPER_TWO, "3": PEPPER_THREE}
    time.sleep(6)  # refresh every second; promotion waits two seconds in this environment
    fresh = new_key(admin, org, "after rotation")
    version = query("SELECT pepper_version FROM api_keys WHERE key_id = %s", fresh["key_id"])[0][0]
    assert version == 3

    headers = {"Authorization": f"Bearer {old_key['api_key']}"}
    assert httpx.get(cluster.url(1) + "/v1/key/status", headers=headers).status_code == 200
    upgraded = _wait_for(
        lambda: query("SELECT pepper_version FROM api_keys WHERE key_id = %s", old_key["key_id"])[0][0] == 3
    )
    assert upgraded, "a key checked under an older version is re-digested under the current one"
    assert httpx.get(cluster.url(2) + "/v1/key/status", headers=headers).status_code == 200


def test_a_removed_pepper_version_stays_until_no_key_refers_to_it(
    cluster: Cluster, admin: httpx.Client, vault: StubVault
) -> None:
    org = new_org(admin, "loadtest", "Retirement org")
    key = generate_key()
    legacy_digest = digest(PEPPER_ONE.encode("utf-8"), key.secret)
    now = datetime.now(UTC)
    execute(
        "INSERT INTO api_keys (key_id, org_id, lineage_id, state, label, digest, pepper_version, last4, "
        "managed, created_at) VALUES (%s, %s, %s, 'active', 'legacy', %s, 1, %s, false, %s)",
        key.key_id,
        org,
        key.key_id,
        legacy_digest,
        key.last4,
        now,
    )
    vault.kv["quotes-api/pepper"] = {"2": PEPPER_TWO, "3": PEPPER_THREE}
    time.sleep(3)
    answer = httpx.get(cluster.url(0) + "/v1/key/status", headers={"Authorization": f"Bearer {key.raw}"})
    assert answer.status_code == 200, "a key still referring to a removed version keeps working"
    moved = _wait_for(
        lambda: query("SELECT pepper_version FROM api_keys WHERE key_id = %s", key.key_id)[0][0] != 1
    )
    assert moved, "the key is re-digested under a current version, after which the old version can retire"


def test_operator_credentials_expire_on_their_own(
    cluster: Cluster, admin: httpx.Client, vault: StubVault
) -> None:
    original = list(vault.kv["quotes-api/operators"]["entries"])
    expired_token = "qop_" + uuid.uuid4().hex
    try:
        vault.kv["quotes-api/operators"] = {
            "entries": [
                *original,
                {
                    "label": "expired-operator",
                    "digest": hashlib.sha256(expired_token.encode()).hexdigest(),
                    "not_after": (datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
                },
            ]
        }
        time.sleep(3)
        refused = httpx.get(
            cluster.url(0) + "/admin/orgs/org_missing", headers={"X-Admin-Token": expired_token}
        )
        assert refused.status_code == 401
        assert refused.json()["error"]["code"] == "invalid_admin_credential"
        assert expired_token not in refused.text
    finally:
        vault.kv["quotes-api/operators"] = {"entries": original}


def test_operator_actions_are_attributed_to_the_entry_label(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "free", "Attribution org")
    actors = query("SELECT actor FROM audit_events WHERE target = %s", org)
    assert actors == [("test-admin",)]
    assert ADMIN_TOKEN not in str(query("SELECT details FROM audit_events WHERE target = %s", org))


def test_a_bootstrapped_operator_credential_works_and_is_stored_only_as_a_digest(
    cluster: Cluster, admin: httpx.Client, vault: StubVault
) -> None:
    token_response = httpx.post(
        f"{VAULT_ADDR}/v1/auth/approle/login", json={"role_id": "quotes-api", "secret_id": "test-secret"}
    )
    vault_token = token_response.json()["auth"]["client_token"]
    env = {**_env(), "VAULT_ADDR": VAULT_ADDR, "VAULT_TOKEN": vault_token}
    result = subprocess.run(
        [sys.executable, "tools/bootstrap_operator.py", "--label", "bootstrap-check", "--days", "1"],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    credential = next(
        line.split(": ", 1)[1] for line in result.stdout.splitlines() if line.startswith("credential: ")
    )
    assert credential.startswith("qop_")
    recognised = _wait_for(
        lambda: (
            httpx.get(
                cluster.url(1) + "/admin/orgs/org_missing", headers={"X-Admin-Token": credential}
            ).status_code
            == 404
        ),
        timeout=10,
    )
    assert recognised, "a valid credential is recognised within one refresh; the organisation does not exist"
    stored = vault.kv["quotes-api/operators"]["entries"]
    assert credential not in str(stored)
    assert any(entry["label"] == "bootstrap-check" for entry in stored)


def test_database_credentials_rotate_without_a_failed_request(
    cluster: Cluster, admin: httpx.Client, vault: StubVault
) -> None:
    port = 8105
    org = new_org(admin, "loadtest", "Lease org")
    key = new_key(admin, org)["api_key"]
    before = len(vault.revoked)
    original_ttl = vault.db_ttl
    vault.db_ttl = 3  # every lease in this test lasts three seconds, so the swap happens during the run
    try:
        cluster.start(port)
        statuses: list[int] = []
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            statuses.append(
                httpx.get(
                    f"http://127.0.0.1:{port}/v1/quote", headers={"Authorization": f"Bearer {key}"}
                ).status_code
            )
            time.sleep(0.2)
    finally:
        vault.db_ttl = original_ttl
        cluster.kill(port)
    assert statuses and set(statuses) == {200}, statuses
    assert len(vault.revoked) - before >= 2, "old leases are revoked after each swap"


def test_the_migration_command_uses_the_migration_credential_and_succeeds(cluster: Cluster) -> None:
    assert cluster.ports
    result = CliRunner().invoke(app, ["migrate"], env=_env())
    assert result.exit_code == 0, result.output
    assert asyncio.run(_migrator_user()) == "quotes"


async def _migrator_user() -> str:
    url = await migrator_url(load_settings(_env()))
    return str(url.username)
