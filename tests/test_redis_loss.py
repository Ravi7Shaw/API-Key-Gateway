"""Losing Redis must not grant a new allowance: counters are rebuilt from the ledger (design 10.4, T-10)."""

import time

import httpx
import redis
from conftest import Cluster, new_key, new_org, query

REDIS_DB_URL = "redis://localhost:6379/1"


def test_quota_stays_exact_when_redis_loses_the_counters(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "tiny", "Redis loss")  # quota 250, 50 per second sustained
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    client = redis.Redis.from_url(REDIS_DB_URL)
    served = 0
    for i in range(260):
        if i == 120:
            for pattern in (f"q:{org}:*", f"b:{org}", f"sv:{org}:*"):
                for name in client.scan_iter(match=pattern):
                    client.delete(name)
        response = httpx.get(cluster.url(i % 3) + "/v1/quote", headers=headers)
        if response.status_code == 200:
            served += 1
        elif response.status_code == 429:
            assert response.json()["error"]["code"] == "quota_exceeded"
            break
        else:
            assert response.status_code == 429, response.text
        time.sleep(0.025)
    assert served == 250, served
    assert query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0] == 250
