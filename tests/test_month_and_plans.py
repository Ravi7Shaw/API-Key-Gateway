"""T-8: month boundaries are exact. T-12: plan changes apply at once and are recorded."""

from datetime import UTC, datetime

import httpx
from conftest import Cluster, clock_headers, new_key, new_org, query


def _ms(year: int, month: int, day: int, hour: int, minute: int, second: int) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp() * 1000)


def test_quota_and_ledger_period_roll_over_at_utc_midnight(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "tiny", "Month rollover")  # quota 250, 50 per second sustained
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    start = _ms(2026, 11, 30, 23, 59, 0)
    for i in range(250):
        at = start + (i // 50) * 1000  # 50 requests per test-second: exactly the refill rate
        response = httpx.get(cluster.url(i % 3) + "/v1/quote", headers={**headers, **clock_headers(at)})
        assert response.status_code == 200, (i, response.text)
    refused = httpx.get(cluster.url(0) + "/v1/quote", headers={**headers, **clock_headers(start + 6_000)})
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "quota_exceeded"
    assert refused.json()["error"]["resets_at"] == "2026-12-01T00:00:00Z"

    before_midnight = httpx.get(
        cluster.url(1) + "/v1/quote",
        headers={**headers, **clock_headers(_ms(2026, 11, 30, 23, 59, 59) + 900)},
    )
    assert before_midnight.status_code == 429

    after = httpx.get(
        cluster.url(2) + "/v1/quote", headers={**headers, **clock_headers(_ms(2026, 12, 1, 0, 0, 0) + 100)}
    )
    assert after.status_code == 200
    periods = dict(query("SELECT period, count(*) FROM usage_events WHERE org_id = %s GROUP BY period", org))
    assert periods == {202611: 250, 202612: 1}


def test_plan_upgrade_applies_on_the_next_request_on_every_instance(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "free", "Upgrade")
    key = new_key(admin, org)["api_key"]
    first = httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {key}"})
    assert first.headers["RateLimit-Limit"] == "5"
    change = admin.put(f"/admin/orgs/{org}/plan", json={"plan": "pro"})
    assert change.status_code == 200 and change.json()["plan_version"] == 1
    for index in range(3):
        response = httpx.get(cluster.url(index) + "/v1/quote", headers={"Authorization": f"Bearer {key}"})
        assert response.headers["RateLimit-Limit"] == "50"
    usage = httpx.get(cluster.url(0) + "/usage", headers={"Authorization": f"Bearer {key}"}).json()
    assert usage["plan"]["name"] == "pro"


def test_a_downgrade_below_usage_needs_confirmation_then_blocks_until_reset(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Downgrade")
    key = new_key(admin, org)["api_key"]
    for i in range(260):
        assert (
            httpx.get(
                cluster.url(i % 3) + "/v1/quote", headers={"Authorization": f"Bearer {key}"}
            ).status_code
            == 200
        )
    refused = admin.put(f"/admin/orgs/{org}/plan", json={"plan": "tiny"})
    assert refused.status_code == 409
    assert refused.json()["error"]["code"] == "would_exceed_quota"
    applied = admin.put(f"/admin/orgs/{org}/plan", json={"plan": "tiny", "confirm_over_quota": True})
    assert applied.status_code == 200
    blocked = httpx.get(cluster.url(1) + "/v1/quote", headers={"Authorization": f"Bearer {key}"})
    assert blocked.status_code == 429 and blocked.json()["error"]["code"] == "quota_exceeded"
    history = query("SELECT count(*), count(effective_to) FROM org_plan_history WHERE org_id = %s", org)[0]
    assert history == (2, 1), "each plan version is recorded; the change closes the earlier one"
