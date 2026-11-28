"""T-3: a stolen Postgres dump or Redis snapshot reveals no usable keys."""

import json

import httpx
import redis
from conftest import Cluster, new_key, new_org, query


def _redis_text() -> str:
    client = redis.Redis.from_url("redis://localhost:6379/1", decode_responses=True)
    parts: list[str] = []
    for name in client.scan_iter(count=1000):
        kind = client.type(name)
        if kind == "hash":
            parts.append(json.dumps(client.hgetall(name)))
        elif kind == "string":
            parts.append(str(client.get(name)))
        parts.append(str(name))
    return "\n".join(parts)


def _postgres_text() -> str:
    tables = [r[0] for r in query("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")]
    parts: list[str] = []
    for table in tables:
        for row in query(f'SELECT * FROM "{table}"'):  # table names come from pg_tables, not from users
            parts.append(repr(row))
    return "\n".join(parts)


def test_no_stored_secret_appears_in_any_store(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "pro", "Dump org")
    keys = [new_key(admin, org, f"dump-{i}")["api_key"] for i in range(3)]
    httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {keys[0]}"})
    haystack = _postgres_text() + "\n" + _redis_text()
    for raw in keys:
        secret = raw.split(".", 1)[1]
        assert raw not in haystack and secret not in haystack
        assert secret[:20] not in haystack


def test_a_stored_digest_does_not_work_as_a_key(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "pro", "Digest org")
    raw = new_key(admin, org)["api_key"]
    key_id = raw[3:15]
    stored_digest = query("SELECT digest FROM api_keys WHERE key_id = %s", key_id)[0][0]
    attempts = [
        f"qk_{key_id}.{stored_digest}",
        f"qk_{key_id}.{stored_digest[:43]}",
        f"qk_{key_id}.{stored_digest.upper()}",
    ]
    for attempt in attempts:
        response = httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {attempt}"})
        assert response.status_code == 401
