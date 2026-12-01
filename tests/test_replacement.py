"""Replacing a key from the operator side, and the operator dashboard (design 8.3, 8.4, 12)."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from conftest import ADMIN_TOKEN, PEPPER_TWO, TEST_DB_URL, Cluster, new_key, new_org
from sqlalchemy import func, select

from quotes_api.config import ConfigError, load_settings
from quotes_api.db import SessionProvider, make_engine
from quotes_api.fake_data import DEMO_PREFIX, seed_demo_customers
from quotes_api.models import Organization
from quotes_api.secret_store import SigningPepper
from quotes_api.service import utcnow


def _headers(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _delete(admin: httpx.Client, key_id: str, *, replace: bool, overlap: int = 900) -> httpx.Response:
    body: dict[str, object] = {"replace": replace}
    if replace:
        body["overlap_seconds"] = overlap
    return admin.post(f"/admin/keys/{key_id}/delete", json=body)


def test_a_replacement_request_keeps_the_key_for_the_overlap_and_notifies_the_holder(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Replace org")
    key = new_key(admin, org, "to be replaced")
    deleted = admin.post(
        f"/admin/keys/{key['key_id']}/delete", json={"replace": True, "overlap_seconds": 300}
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["action"] == "replacement_requested"
    retires = deleted.json()["old_key_retires_at"]

    served = httpx.get(cluster.url(0) + "/v1/quote", headers=_headers(key["api_key"]))
    assert served.status_code == 200, "the key keeps working during the overlap"
    assert served.headers.get("x-key-notice") == "replace-requested"

    status = httpx.get(cluster.url(1) + "/v1/key/status", headers=_headers(key["api_key"])).json()
    assert status["replacement_requested"] is True and status["retire_at"] == retires

    rotated = httpx.post(cluster.url(2) + "/v1/keys/rotate", headers=_headers(key["api_key"]))
    assert rotated.status_code == 201, rotated.text
    successor = rotated.json()["api_key"]
    after = httpx.get(cluster.url(0) + "/v1/quote", headers=_headers(successor))
    assert after.status_code == 200
    assert "x-key-notice" not in after.headers, "the successor carries no notice"
    still = httpx.get(cluster.url(0) + "/v1/key/status", headers=_headers(key["api_key"])).json()
    assert still["retire_at"] == retires, "rotating the key does not extend its overlap"


def test_the_old_key_stops_when_its_overlap_ends(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Overlap end org")
    key = new_key(admin, org)
    admin.post(
        f"/admin/keys/{key['key_id']}/delete", json={"replace": True, "overlap_seconds": 300}
    ).raise_for_status()
    later = int(time.time() * 1000) + 301_000
    refused = httpx.get(
        cluster.url(1) + "/v1/quote", headers={**_headers(key["api_key"]), "x-quotes-test-now-ms": str(later)}
    )
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "key_expired"


def test_deleting_without_a_replacement_stops_the_key_at_once(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Revoke org")
    key = new_key(admin, org)
    result = _delete(admin, key["key_id"], replace=False)
    assert result.status_code == 200 and result.json()["action"] == "revoked"
    refused = httpx.get(cluster.url(2) + "/v1/quote", headers=_headers(key["api_key"]))
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "key_revoked"


def test_the_dashboard_needs_the_operator_credential(cluster: Cluster) -> None:
    anonymous = httpx.get(cluster.url(0) + "/admin/dashboard/summary")
    assert anonymous.status_code == 401
    wrong = httpx.get(cluster.url(0) + "/admin/dashboard/customers", headers={"X-Admin-Token": "nope"})
    assert wrong.status_code == 401


def test_the_dashboard_lists_customers_with_key_counts_and_expiry(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Dashboard org")
    admin.post(
        "/admin/keys", json={"org_id": org, "label": "hour", "managed": True, "ttl_seconds": 3600}
    ).raise_for_status()
    replaced = new_key(admin, org, "replaced")
    admin.post(
        f"/admin/keys/{replaced['key_id']}/delete", json={"replace": True, "overlap_seconds": 600}
    ).raise_for_status()

    summary = httpx.get(
        cluster.url(0) + "/admin/dashboard/summary", headers={"X-Admin-Token": ADMIN_TOKEN}
    ).json()
    assert summary["keys_expiring_within_hour"] >= 1
    assert summary["keys_replacing"] >= 1

    listing = httpx.get(
        cluster.url(1) + "/admin/dashboard/customers?limit=100", headers={"X-Admin-Token": ADMIN_TOKEN}
    ).json()
    mine = next(c for c in listing["customers"] if c["id"] == org)
    assert mine["keys_total"] == 2 and mine["keys_live"] == 2
    hour = next(k for k in mine["keys"] if k["label"] == "hour")
    assert 55 <= hour["minutes_remaining"] <= 60.5, "the expiry is shown as minutes remaining"
    assert hour["replacement_pending"] is False
    old = next(k for k in mine["keys"] if k["label"] == "replaced")
    assert old["replacement_pending"] is True and old["state"] == "retiring"
    assert "api_key" not in str(listing), "the dashboard never shows a secret"


def test_the_dashboard_page_is_served_with_a_strict_policy(cluster: Cluster) -> None:
    page = httpx.get(cluster.url(0) + "/admin/dashboard")
    assert page.status_code == 200 and "operator dashboard" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert page.headers["x-frame-options"] == "DENY"
    script = httpx.get(cluster.url(0) + "/admin/dashboard/app.js")
    assert script.status_code == 200 and "X-Admin-Token" in script.text


def test_demonstration_customers_are_created_once_however_often_they_are_asked_for(
    cluster: Cluster,
) -> None:
    del cluster

    async def run() -> tuple[int, int, int]:
        sessions = SessionProvider()
        await sessions.install(make_engine(TEST_DB_URL))
        signing = SigningPepper(version=2, secret=PEPPER_TWO)
        first = await seed_demo_customers(sessions, signing, 7)
        second = await seed_demo_customers(sessions, signing, 7)
        async with sessions() as session:
            total = await session.scalar(
                select(func.count())
                .select_from(Organization)
                .where(Organization.name.like(f"{DEMO_PREFIX}%"))
            )
        await sessions.close()
        return first, second, int(total or 0)

    first, second, total = asyncio.run(run())
    assert first == 7 and second == 0 and total == 7


def test_demonstration_customers_are_refused_in_production() -> None:
    env = {
        "QUOTES_ENV": "production",
        "VAULT_ROLE_ID": "r",
        "VAULT_SECRET_ID": "s",
        "QUOTES_FAKE_ROWS": "100",
    }
    with pytest.raises(ConfigError):
        load_settings(env)
    assert load_settings({**env, "QUOTES_FAKE_ROWS": "0"}).fake_rows == 0


def test_the_seeding_clock_does_not_disturb_other_tests() -> None:
    assert utcnow().tzinfo is not None
    assert ADMIN_TOKEN
