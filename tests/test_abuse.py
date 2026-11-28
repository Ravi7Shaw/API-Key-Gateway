"""Abuse: three warnings, then a block; polite clients collect nothing (design 13.4, D-28)."""

import httpx
from conftest import TEST_CLOCK, Cluster, clock_headers, minute_now_ms, new_key, new_org, query

MINUTE = 60_000


def _spam_one_minute(cluster: Cluster, key: str, at_ms: int) -> list[httpx.Response]:
    """Drain the bucket (100 admitted at one instant), then retry twice straight away."""
    headers = {"Authorization": f"Bearer {key}", **clock_headers(at_ms)}
    responses = [httpx.get(cluster.url(0) + "/v1/quote", headers=headers) for _ in range(100)]
    responses += [httpx.get(cluster.url(1) + "/v1/quote", headers=headers) for _ in range(3)]
    return responses[100:]


def test_three_warnings_then_a_block_with_exact_timing(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "abuse", "Spammer")
    key = new_key(admin, org)["api_key"]
    t0 = minute_now_ms(10)
    warnings: list[str] = []
    for minute in range(4):
        rejected = _spam_one_minute(cluster, key, t0 + minute * MINUTE)
        if minute < 3:
            assert all(r.status_code == 429 for r in rejected)
            assert all(r.json()["error"]["code"] == "rate_limited" for r in rejected)
            warnings.append(rejected[-1].headers.get("X-Abuse-Warning", ""))
        else:
            assert rejected[0].status_code == 429 and rejected[0].json()["error"]["code"] == "rate_limited"
            assert rejected[-1].status_code == 429 and rejected[-1].json()["error"]["code"] == "abuse_blocked"
            assert rejected[-1].headers["Retry-After"] == "900"
    assert warnings == ["strike=1 of 3", "strike=2 of 3", "strike=3 of 3"]

    blocked = httpx.get(
        cluster.url(2) + "/v1/quote",
        headers={"Authorization": f"Bearer {key}", **clock_headers(t0 + 3 * MINUTE + 1000)},
    )
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "abuse_blocked"
    billed = query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0]
    assert billed == 100 * 4, "rejected and blocked requests are never charged"
    events = admin.get(f"/admin/orgs/{org}/abuse").json()["events"]
    assert [e["kind"] for e in events].count("warning") == 3 and [e["kind"] for e in events].count(
        "block"
    ) == 1


def test_a_block_doubles_when_it_repeats_within_a_day(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "abuse", "Repeat spammer")
    key = new_key(admin, org)["api_key"]
    t0 = minute_now_ms(40)
    for minute in range(4):
        _spam_one_minute(cluster, key, t0 + minute * MINUTE)
    start = t0 + 3 * MINUTE + 900_000 + 1000  # just after the first 15-minute block ends
    for minute in range(4):
        rejected = _spam_one_minute(cluster, key, start + minute * MINUTE)
    assert rejected[-1].json()["error"]["code"] == "abuse_blocked"
    assert rejected[-1].headers["Retry-After"] == "1800"


def test_polite_clients_that_wait_for_retry_after_collect_no_strikes(
    cluster: Cluster, admin: httpx.Client
) -> None:
    """Send until the first 429, then wait the Retry-After exactly, and repeat.

    A patient client never sends a second request before the wait ends.
    """
    org = new_org(admin, "abuse", "Polite client")
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    t = minute_now_ms(80)
    for round_number in range(5):
        index = round_number % 3
        limited = None
        for _ in range(300):
            response = httpx.get(cluster.url(index) + "/v1/quote", headers={**headers, **clock_headers(t)})
            if response.status_code == 429:
                limited = response
                break
            assert response.status_code == 200 and "X-Abuse-Warning" not in response.headers
        assert limited is not None
        assert limited.json()["error"]["code"] == "rate_limited"
        assert "X-Abuse-Warning" not in limited.headers, (
            "the first rejection of a patient client is not a strike"
        )
        t += int(limited.headers["Retry-After"]) * 1000
    assert admin.get(f"/admin/orgs/{org}/abuse").json()["current_strikes"] == 0


def test_unblock_lifts_a_block_early(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "abuse", "Unblock me")
    key = new_key(admin, org)["api_key"]
    t0 = minute_now_ms(120)
    for minute in range(4):
        _spam_one_minute(cluster, key, t0 + minute * MINUTE)
    during = httpx.get(
        cluster.url(0) + "/v1/quote",
        headers={"Authorization": f"Bearer {key}", **clock_headers(t0 + 4 * MINUTE)},
    )
    assert during.json()["error"]["code"] == "abuse_blocked"
    assert admin.post(f"/admin/orgs/{org}/unblock").status_code == 200
    after = httpx.get(
        cluster.url(1) + "/v1/quote",
        headers={"Authorization": f"Bearer {key}", **clock_headers(t0 + 5 * MINUTE)},
    )
    assert after.status_code == 200
    assert TEST_CLOCK == "x-quotes-test-now-ms"
