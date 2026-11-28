"""T-1: limits are correct with several instances running, and exactly match the ledger."""

import asyncio
import time

import httpx
import pytest
from conftest import Cluster, new_key, new_org, query


@pytest.mark.asyncio
async def test_burst_is_exact_across_three_instances(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "pro", "Burst org")
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    urls = [cluster.url(i % len(cluster.ports)) + "/v1/quote" for i in range(400)]
    async with httpx.AsyncClient(timeout=30) as client:
        started = time.monotonic()
        results = await asyncio.gather(*(client.get(u, headers=headers) for u in urls))
        elapsed = time.monotonic() - started
    served = sum(1 for r in results if r.status_code == 200)
    limited = sum(1 for r in results if r.status_code == 429)
    assert served + limited == 400, {r.status_code for r in results}
    # Bucket starts full at 100, refills 50 per second. Nothing else may pass.
    assert 100 <= served <= 100 + 50 * (elapsed + 1), (served, elapsed)
    ledger = query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0]
    assert ledger == served, "every admitted request that returned 200 must have exactly one ledger row"


@pytest.mark.asyncio
async def test_two_bursts_never_admit_more_than_the_refill_allows(
    cluster: Cluster, admin: httpx.Client
) -> None:
    """Two bursts from a full bucket, across instances.

    The admitted total must equal 100 plus the refill over the window.
    """
    org = new_org(admin, "pro", "Two-burst org")
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(timeout=30) as client:
        started = time.monotonic()
        first = await asyncio.gather(
            *(client.get(cluster.url(i % 3) + "/v1/quote", headers=headers) for i in range(150))
        )
        second = await asyncio.gather(
            *(client.get(cluster.url((i + 1) % 3) + "/v1/quote", headers=headers) for i in range(150))
        )
        elapsed = time.monotonic() - started
    total_200 = sum(r.status_code == 200 for r in first + second)
    assert 100 <= total_200 <= 100 + 50 * (elapsed + 1), (total_200, elapsed)
    assert query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0] == total_200
