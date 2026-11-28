"""Keys that expire, and key holders that rotate their own key before expiry (design 8.3, 9.1)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from conftest import Cluster, new_org


def _expiring_key(admin: httpx.Client, org: str, ttl_seconds: int = 3600) -> dict[str, object]:
    response = admin.post(
        "/admin/keys",
        json={"org_id": org, "label": "expiring", "managed": True, "ttl_seconds": ttl_seconds},
    )
    response.raise_for_status()
    return dict(response.json())


def _minutes_until(stamp: str) -> float:
    expires = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (expires - datetime.now(UTC)).total_seconds() / 60


def test_a_managed_key_reports_its_expiry_one_hour_out(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Expiry org")
    key = _expiring_key(admin, org)
    status = httpx.get(
        cluster.url(0) + "/v1/key/status", headers={"Authorization": f"Bearer {key['api_key']}"}
    )
    assert status.status_code == 200
    minutes = _minutes_until(status.json()["expires_at"])
    assert 58 <= minutes <= 60.5, minutes


def test_the_holder_rotates_its_own_key_and_the_old_one_keeps_working_through_overlap(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Self rotate org")
    key = _expiring_key(admin, org)
    old = str(key["api_key"])
    rotated = httpx.post(cluster.url(1) + "/v1/keys/rotate", headers={"Authorization": f"Bearer {old}"})
    assert rotated.status_code == 201, rotated.text
    body = rotated.json()
    assert body["api_key"] != old and body["replaces"] == key["key_id"]
    assert 58 <= _minutes_until(body["expires_at"]) <= 60.5, "the successor keeps the one-hour lifetime"
    new_headers = {"Authorization": f"Bearer {body['api_key']}"}
    assert httpx.get(cluster.url(2) + "/v1/key/status", headers=new_headers).status_code == 200
    assert (
        httpx.get(cluster.url(2) + "/v1/key/status", headers={"Authorization": f"Bearer {old}"}).status_code
        == 200
    )


def test_a_key_that_is_already_retiring_cannot_be_rotated(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Retiring org")
    key = _expiring_key(admin, org)
    old = str(key["api_key"])
    first = httpx.post(cluster.url(0) + "/v1/keys/rotate", headers={"Authorization": f"Bearer {old}"})
    assert first.status_code == 201
    second = httpx.post(cluster.url(1) + "/v1/keys/rotate", headers={"Authorization": f"Bearer {old}"})
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "key_not_active"


def test_rotation_is_limited_per_lineage_per_hour(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Rotation limit org")
    current = str(_expiring_key(admin, org)["api_key"])
    refused = None
    for index in range(7):
        response = httpx.post(
            cluster.url(index % 3) + "/v1/keys/rotate", headers={"Authorization": f"Bearer {current}"}
        )
        if response.status_code == 429:
            refused = response
            break
        assert response.status_code == 201
        current = str(response.json()["api_key"])
    assert refused is not None, "the seventh rotation in an hour must be refused"
    assert refused.json()["error"]["code"] == "rotation_rate_limited"
    assert refused.headers["Retry-After"] == "600"


def test_a_malformed_or_unknown_key_cannot_rotate(cluster: Cluster) -> None:
    response = httpx.post(
        cluster.url(0) + "/v1/keys/rotate", headers={"Authorization": "Bearer qk_zzzzzzzzzzzz." + "A" * 43}
    )
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_key"
