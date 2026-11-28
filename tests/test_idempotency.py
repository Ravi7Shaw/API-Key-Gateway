"""T-5: a retry with the same Idempotency-Key is replayed, costs nothing, and writes no second ledger row."""

import asyncio

import httpx
import pytest
from conftest import Cluster, new_key, new_org, query


@pytest.mark.asyncio
async def test_fifty_retried_requests_make_fifty_rows(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Idempotent org")
    key = new_key(admin, org)["api_key"]
    base = {"Authorization": f"Bearer {key}"}
    async with httpx.AsyncClient(timeout=30) as client:

        async def send_twice(i: int) -> tuple[int, int, str]:
            headers = {**base, "Idempotency-Key": f"order-{i}"}
            first = await client.get(cluster.url(i % 3) + "/v1/quote", headers=headers)
            second = await client.get(cluster.url((i + 1) % 3) + "/v1/quote", headers=headers)
            assert first.status_code == 200
            assert second.headers.get("Idempotent-Replay") == "true"
            return first.status_code, second.status_code, second.text

        results = await asyncio.gather(*(send_twice(i) for i in range(50)))
    assert all(a == 200 and b == 200 for a, b, _ in results)
    assert query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0] == 50
    async with httpx.AsyncClient(timeout=30) as client:
        usage = (await client.get(cluster.url(0) + "/usage", headers=base)).json()
    assert usage["used"] == 50


def test_replay_body_is_identical_to_the_first_response(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Replay org")
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}", "Idempotency-Key": "same-body"}
    first = httpx.get(cluster.url(0) + "/v1/quote", headers=headers)
    second = httpx.get(cluster.url(2) + "/v1/quote", headers=headers)
    assert first.json() == second.json()
