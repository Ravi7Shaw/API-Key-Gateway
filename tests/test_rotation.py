"""Rotation never breaks a running system; revoke is immediate on every instance (design 9, T-6, T-7)."""

import time

import httpx
from conftest import Cluster, new_key, new_org, query


def _get(cluster: Cluster, index: int, key: str, at_ms: int | None = None) -> httpx.Response:
    headers = {"Authorization": f"Bearer {key}"}
    if at_ms is not None:
        headers["x-quotes-test-now-ms"] = str(at_ms)
    return httpx.get(cluster.url(index) + "/v1/quote", headers=headers)


def test_rotation_keeps_both_keys_working_through_the_overlap(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Rotator")
    old = new_key(admin, org, "billing")
    successor = admin.post(f"/admin/keys/{old['key_id']}/rotate").json()
    assert successor["api_key"] != old["api_key"]
    for index in range(3):
        assert _get(cluster, index, old["api_key"]).status_code == 200
        assert _get(cluster, index, successor["api_key"]).status_code == 200
    states = {
        k["key_id"]: k["state"] for k in admin.get("/admin/keys", params={"org_id": org}).json()["keys"]
    }
    assert states[old["key_id"]] == "retiring" and states[successor["key_id"]] == "active"


def test_old_key_stops_after_the_overlap_on_every_instance(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Overlap ends")
    old = new_key(admin, org)
    successor = admin.post(f"/admin/keys/{old['key_id']}/rotate").json()
    later = int(time.time() * 1000) + 601_000  # just past the 10-minute minimum overlap
    for index in range(3):
        refused = _get(cluster, index, old["api_key"], later)
        assert refused.status_code == 401 and refused.json()["error"]["code"] == "key_expired"
        assert _get(cluster, index, successor["api_key"], later).status_code == 200


def test_revoking_a_lineage_kills_every_key_on_every_instance_at_once(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Revoked")
    first = new_key(admin, org)
    second = admin.post(f"/admin/keys/{first['key_id']}/rotate").json()
    response = admin.post(f"/admin/keys/{second['key_id']}/revoke", json={"scope": "lineage"})
    assert response.status_code == 200 and len(response.json()["revoked"]) == 2
    for index in range(3):
        assert _get(cluster, index, first["api_key"]).json()["error"]["code"] == "key_revoked"
        assert _get(cluster, index, second["api_key"]).json()["error"]["code"] == "key_revoked"
    states = {r[0]: r[1] for r in query("SELECT key_id, state FROM api_keys WHERE org_id = %s", org)}
    assert set(states.values()) == {"revoked"}


def test_revoking_one_key_leaves_its_lineage_alone_when_asked(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Key only")
    first = new_key(admin, org)
    second = admin.post(f"/admin/keys/{first['key_id']}/rotate").json()
    admin.post(f"/admin/keys/{first['key_id']}/revoke", json={"scope": "key"})
    assert _get(cluster, 1, first["api_key"]).json()["error"]["code"] == "key_revoked"
    assert _get(cluster, 1, second["api_key"]).status_code == 200
