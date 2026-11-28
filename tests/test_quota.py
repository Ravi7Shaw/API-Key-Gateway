"""Monthly quota is a hard stop, exact, and reported with a reset time (design D-03, 6.3)."""

import asyncio
import re
import time

import httpx
import pytest
from conftest import Cluster, minute_now_ms, new_key, new_org, query


def test_quota_is_exactly_the_allowance(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "tiny", "Quota org")  # quota 250, rate 50/s, burst 100
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    served = 0
    for i in range(255):
        response = httpx.get(cluster.url(i % 3) + "/v1/quote", headers=headers)
        if response.status_code == 200:
            served += 1
        elif response.status_code == 429:
            assert response.json()["error"]["code"] == "quota_exceeded"
            break
        time.sleep(0.025)  # stay under the refill rate so only the quota can refuse
    assert served == 250
    assert query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0] == 250
    assert response.status_code == 429
    assert "resets_at" in response.json()["error"] and response.headers.get("Retry-After")


@pytest.mark.asyncio
async def test_429_bodies_carry_retry_and_reset_information(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "tiny", "Headers org")
    key = new_key(admin, org)["api_key"]
    # Pin the test clock so the whole burst lands on one instant and no refill can help it.
    headers = {"Authorization": f"Bearer {key}", "x-quotes-test-now-ms": str(minute_now_ms(200))}
    async with httpx.AsyncClient(timeout=30) as client:
        results = await asyncio.gather(
            *(client.get(cluster.url(i % 3) + "/v1/quote", headers=headers) for i in range(150))
        )
    limited = [r for r in results if r.status_code == 429]
    assert limited, "a burst of 150 must exceed the burst of 100"
    response = limited[0]
    error = response.json()["error"]
    assert error["code"] == "rate_limited"
    assert int(response.headers["Retry-After"]) >= 1
    assert error["retry_after_seconds"] == int(response.headers["Retry-After"])
    # A warning appears only when a rejection is a strike (an early retry).
    # When it appears, it must be well formed.
    for rejected in limited:
        warning = rejected.headers.get("X-Abuse-Warning")
        assert warning is None or re.fullmatch(r"strike=[1-3] of 3", warning)
