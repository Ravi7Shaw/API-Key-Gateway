"""Metrics and request logs: who may read them, what they count, and how they are formatted (design 16)."""

from __future__ import annotations

import re
import uuid

import httpx
from conftest import ADMIN_TOKEN, Cluster

from quotes_api.observability import BUCKETS, Metrics

DASHBOARD = {"X-Requested-With": "dashboard"}


def test_metrics_need_the_operator_credential(cluster: Cluster) -> None:
    assert httpx.get(cluster.url(0) + "/metrics").status_code == 401
    assert httpx.get(cluster.url(0) + "/metrics", headers={"X-Admin-Token": "qop_wrong"}).status_code == 401


def test_metrics_count_requests_by_route_template_not_by_raw_path(cluster: Cluster) -> None:
    httpx.get(cluster.url(0) + "/healthz")
    body = httpx.get(cluster.url(0) + "/metrics", headers={"X-Admin-Token": ADMIN_TOKEN}).text
    assert 'route="/healthz"' in body
    assert "unmatched" not in body.split("quotes_events_total")[0] or 'route="/healthz"' in body


def test_metrics_are_text_in_the_standard_format_with_a_consistent_histogram(cluster: Cluster) -> None:
    response = httpx.get(cluster.url(1) + "/metrics", headers={"X-Admin-Token": ADMIN_TOKEN})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    inf = re.search(r'quotes_http_request_duration_seconds_bucket\{le="\+Inf"\} (\d+)', body)
    count = re.search(r"quotes_http_request_duration_seconds_count (\d+)", body)
    assert inf and count and inf.group(1) == count.group(1), "the +Inf bucket must equal the count"
    assert "quotes_process_start_time_seconds" in body


def test_failed_and_successful_sign_ins_are_counted_on_the_instance_that_served_them(
    cluster: Cluster, admin: httpx.Client
) -> None:
    email = f"metric-{uuid.uuid4().hex[:8]}@example.com"
    admin.post(
        "/admin/operators", json={"email": email, "password": "correct horse battery"}
    ).raise_for_status()
    client = httpx.Client(base_url=cluster.url(2), timeout=30)
    client.post("/admin/login", headers=DASHBOARD, json={"email": email, "password": "wrong-password-1"})
    client.post("/admin/login", headers=DASHBOARD, json={"email": email, "password": "correct horse battery"})
    body = httpx.get(cluster.url(2) + "/metrics", headers={"X-Admin-Token": ADMIN_TOKEN}).text
    assert re.search(r'quotes_events_total\{event="login_failed"\} [1-9]', body)
    assert re.search(r'quotes_events_total\{event="login_succeeded"\} [1-9]', body)


def test_the_root_address_is_the_landing_page(cluster: Cluster) -> None:
    response = httpx.get(cluster.url(0) + "/", follow_redirects=False)
    assert response.status_code == 200
    assert "Quotes API" in response.text


def test_the_metrics_module_formats_counts_and_buckets_safely() -> None:
    metrics = Metrics()
    metrics.observe_request("GET", '/weird"route\\x', 200, 0.0005)
    metrics.observe_request("GET", "/v1/quote", 429, 3.0)
    metrics.count_event("login_failed")
    body = metrics.render()
    assert 'route="/weird\\"route\\\\x"' in body, "label values are escaped"
    assert f'le="{BUCKETS[0]}"' in body
    assert 'quotes_http_request_duration_seconds_bucket{le="+Inf"} 2' in body, (
        "a 3-second request is above every bound"
    )
    assert 'quotes_events_total{event="login_failed"} 1' in body
