"""Usage over WebSocket: pushes after commit, single-use tickets, agreement with GET /usage."""

import json
import time

import httpx
from conftest import Cluster, new_key, new_org
from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect
from websockets.typing import Subprotocol


def test_stream_reports_usage_after_each_commit_and_matches_get_usage(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "loadtest", "Streamed")
    key = new_key(admin, org)["api_key"]
    headers = {"Authorization": f"Bearer {key}"}
    ticket = httpx.post(cluster.url(0) + "/v1/usage/stream-ticket", headers=headers).json()["ticket"]
    url = cluster.url(0).replace("http", "ws") + "/v1/usage/stream"
    with connect(url, subprotocols=[Subprotocol("quotes.v1"), Subprotocol(f"ticket.{ticket}")]) as ws:
        assert ws.subprotocol == "quotes.v1"
        for index in range(3):
            assert httpx.get(cluster.url(index) + "/v1/quote", headers=headers).status_code == 200
        seen: list[dict[str, object]] = []
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and not any(m.get("used") == 3 for m in seen):
            seen.append(json.loads(ws.recv(timeout=5)))
    updates = [m for m in seen if m["type"] == "usage.updated"]
    assert updates and updates[-1]["used"] == 3
    assert updates[-1]["amount_paise"] == 150
    seqs = [int(str(m["seq"])) for m in updates]
    assert seqs == sorted(seqs) and len(set(seqs)) == len(seqs)
    assert all(m["org_id"] == org for m in updates)
    assert httpx.get(cluster.url(2) + "/usage", headers=headers).json()["used"] == 3


def test_a_ticket_works_once_and_cannot_be_reused(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "loadtest", "Ticket once")
    key = new_key(admin, org)["api_key"]
    ticket = httpx.post(
        cluster.url(0) + "/v1/usage/stream-ticket", headers={"Authorization": f"Bearer {key}"}
    ).json()["ticket"]
    url = cluster.url(1).replace("http", "ws") + "/v1/usage/stream"
    with connect(url, subprotocols=[Subprotocol("quotes.v1"), Subprotocol(f"ticket.{ticket}")]):
        pass
    try:
        with connect(url, subprotocols=[Subprotocol("quotes.v1"), Subprotocol(f"ticket.{ticket}")]) as again:
            again.recv(timeout=2)
        raise AssertionError("a used ticket must be refused")
    except InvalidStatus as refused:
        assert refused.response.status_code == 403


def test_a_stream_without_a_ticket_is_refused(cluster: Cluster) -> None:
    url = cluster.url(0).replace("http", "ws") + "/v1/usage/stream"
    try:
        with connect(url, subprotocols=[Subprotocol("quotes.v1")]) as ws:
            ws.recv(timeout=2)
        raise AssertionError("no ticket must not connect")
    except InvalidStatus as refused:
        assert refused.response.status_code == 403
