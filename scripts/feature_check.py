#!/usr/bin/env python3
"""Check every feature of a running service, one line per check.

Run it from the project folder, while the service is up (./start-local.sh, or a deployed site):

    python3 scripts/feature_check.py

The address comes from QUOTES_WEBSITE_URL, or mentor/website.json, or http://127.0.0.1:8080.
The operator credential comes from QUOTES_ADMIN_CREDENTIAL, or demo/out/operator_token.txt.
Each run creates its own test company, keys and accounts, marked with a random tag. It changes no other data.
The exit code is 0 only if every check passes.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "client" / "quotes_cli.py"
DASHBOARD = {"X-Requested-With": "dashboard"}
KEY_PATTERN = re.compile(r"qk_[a-z0-9]{12}\.[A-Za-z0-9_-]{43}")


def website() -> str:
    if os.environ.get("QUOTES_WEBSITE_URL"):
        return os.environ["QUOTES_WEBSITE_URL"].rstrip("/")
    site = ROOT / "mentor" / "website.json"
    if site.exists():
        url = str(json.loads(site.read_text(encoding="utf-8")).get("website_url", "")).rstrip("/")
        if url:
            return url
    return "http://127.0.0.1:8080"


def operator_credential() -> str:
    if os.environ.get("QUOTES_ADMIN_CREDENTIAL"):
        return os.environ["QUOTES_ADMIN_CREDENTIAL"].strip()
    token = ROOT / "demo" / "out" / "operator_token.txt"
    if token.exists():
        return token.read_text(encoding="utf-8").strip()
    raise SystemExit("No operator credential. Set QUOTES_ADMIN_CREDENTIAL, or start the demo first.")


BASE = website()
OP = operator_credential()
TAG = secrets.token_hex(3)
ADMIN = httpx.Client(base_url=BASE, headers={"X-Admin-Token": OP}, timeout=30)
ANON = httpx.Client(base_url=BASE, timeout=30)
STATE: dict[str, object] = {}
RESULTS: list[tuple[str, bool, str]] = []


def cli(*args: str, config: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "QUOTES_WEBSITE_URL": BASE, "QUOTES_ADMIN_CREDENTIAL": OP}
    command = [sys.executable, str(CLI), *args]
    if config is not None and args and args[0] == "dev":
        command = [sys.executable, str(CLI), "dev", "--config-dir", str(config), *args[1:]]
    return subprocess.run(command, capture_output=True, text=True, env=env, timeout=120, check=False)


def server_now() -> datetime:
    """The server's own clock, from the Date header. Your computer's clock may be out of step."""
    stamp = ANON.get("/healthz").headers.get("date")
    return parsedate_to_datetime(stamp) if stamp else datetime.now(UTC)


def minutes_until(stamp: str) -> float:
    return (datetime.fromisoformat(stamp.replace("Z", "+00:00")) - server_now()).total_seconds() / 60


def check_landing() -> None:
    page = ANON.get("/")
    assert page.status_code == 200 and "Create a developer account" in page.text, page.status_code
    assert page.headers["content-type"].startswith("text/html")


def check_developer_page() -> None:
    page = ANON.get("/dev")
    assert page.status_code == 200 and "developer account" in page.text
    assert "script-src 'self'" in page.headers["content-security-policy"]


def check_dashboard_page() -> None:
    page = ANON.get("/admin/dashboard")
    assert page.status_code == 200 and "operator dashboard" in page.text
    assert page.headers["x-frame-options"] == "DENY"


def check_metrics() -> None:
    assert ANON.get("/metrics").status_code == 401, "metrics must need the operator credential"
    body = ADMIN.get("/metrics").text
    assert "quotes_http_requests_total" in body and "quotes_http_request_duration_seconds_count" in body


def check_summary_and_paging() -> None:
    summary = ADMIN.get("/admin/dashboard/summary").json()
    assert isinstance(summary["keys_live"], int) and "amount_paise_this_period" in summary
    page = ADMIN.get("/admin/dashboard/customers", params={"limit": 5, "offset": 0}).json()
    assert len(page["customers"]) <= 5 and page["total"] >= 1
    assert ADMIN.get("/admin/dashboard/customers", params={"limit": 101}).status_code == 422


def check_create_company_and_key() -> None:
    org = ADMIN.post("/admin/orgs", json={"name": f"Feature check {TAG}", "plan": "pro"})
    assert org.status_code == 201, org.text
    STATE["org"] = org.json()["id"]
    key = ADMIN.post(
        "/admin/keys", json={"org_id": STATE["org"], "label": "feature", "managed": True, "ttl_seconds": 3600}
    )
    assert key.status_code == 201, key.text
    STATE["key"] = key.json()["api_key"]
    STATE["key_id"] = key.json()["key_id"]
    left = minutes_until(key.json()["expires_at"])
    assert 58 <= left <= 60.5, f"a 60-minute key should expire in about 60 minutes, not {left:.1f}"


def check_key_serves_quotes() -> None:
    served = httpx.get(f"{BASE}/v1/quote", headers={"Authorization": f"Bearer {STATE['key']}"}, timeout=30)
    assert served.status_code == 200, served.text
    assert served.json().get("request_id"), "every quote carries a request id"


def check_operator_sign_in() -> None:
    email = f"ops-{TAG}@example.com"
    password = f"feature-check-{TAG}-pass"
    created = ADMIN.post("/admin/operators", json={"email": email, "password": password})
    assert created.status_code == 201, created.text
    session = httpx.Client(base_url=BASE, timeout=30)
    signed_in = session.post("/admin/login", headers=DASHBOARD, json={"email": email, "password": password})
    assert signed_in.status_code == 200, signed_in.text
    assert session.get("/admin/session").json()["email"] == email
    assert session.get("/admin/dashboard/summary").status_code == 200
    assert session.post("/admin/logout", headers=DASHBOARD).status_code == 200
    assert session.get("/admin/session").status_code == 401


def check_command_line_admin() -> None:
    summary = cli("admin", "summary")
    assert summary.returncode == 0 and "live keys:" in summary.stdout, summary.stderr
    listing = cli("admin", "customers", "--limit", "5")
    assert listing.returncode == 0 and "customers shown" in listing.stdout, listing.stderr
    made = cli("admin", "create-key", str(STATE["org"]), "--label", "cli", "--ttl", "1d")
    assert made.returncode == 0 and KEY_PATTERN.search(made.stdout), made.stderr


def check_command_line_developer_and_replacement() -> None:
    """Save the key, let the operator replace it, and check that the command line renews it by itself."""
    config = Path(tempfile.mkdtemp(prefix="feature-check-")) / "config"
    setup = cli("dev", "setup", "--api-key", str(STATE["key"]), "--website", BASE, config=config)
    assert setup.returncode == 0 and "All 9 checks passed" in setup.stdout, setup.stdout + setup.stderr
    status = cli("dev", "status", config=config)
    assert status.returncode == 0 and "key state:   active" in status.stdout
    old = str(STATE["key"])
    key_id = old[3:].split(".", 1)[0]
    replaced = ADMIN.post(f"/admin/keys/{key_id}/delete", json={"replace": True, "overlap_seconds": 300})
    assert replaced.status_code == 200, replaced.text
    before = json.loads((config / "config.json").read_text(encoding="utf-8"))["api_key"]
    status = cli("dev", "status", config=config)
    after = json.loads((config / "config.json").read_text(encoding="utf-8"))["api_key"]
    assert after != before, "the command line must save the new key by itself"
    assert old not in status.stdout + status.stderr and after not in status.stdout + status.stderr
    assert (
        httpx.get(f"{BASE}/v1/quote", headers={"Authorization": f"Bearer {after}"}, timeout=30).status_code
        == 200
    )
    STATE["config"] = str(config)
    STATE["renewed"] = after


def check_revocation_stops_the_key() -> None:
    renewed = str(STATE["renewed"])
    key_id = renewed[3:].split(".", 1)[0]
    revoked = ADMIN.post(f"/admin/keys/{key_id}/delete", json={"replace": False})
    assert revoked.status_code == 200, revoked.text
    refused = cli("dev", "quote", config=Path(str(STATE["config"])))
    assert refused.returncode == 1 and "key_revoked" in refused.stderr, refused.stdout + refused.stderr


def check_developer_account() -> None:
    dev = httpx.Client(base_url=BASE, timeout=30)
    email = f"dev-{TAG}@example.com"
    signup = dev.post(
        "/dev/signup",
        headers=DASHBOARD,
        json={"company": f"Dev Check {TAG}", "email": email, "password": f"dev-check-{TAG}-pass"},
    )
    assert signup.status_code == 201, signup.text
    account = dev.get("/dev/account").json()
    assert account["plan"]["name"] == "free" and account["usage"]["used"] == 0
    made = dev.post("/dev/keys", headers=DASHBOARD, json={"label": "dev-check", "ttl_seconds": 3600})
    assert made.status_code == 201, made.text
    dev_key = made.json()["api_key"]
    assert (
        httpx.get(f"{BASE}/v1/quote", headers={"Authorization": f"Bearer {dev_key}"}, timeout=30).status_code
        == 200
    )
    assert "api_key" not in str(dev.get("/dev/account").json()), "the account page never shows a secret"
    other = dev.post(
        f"/dev/keys/{STATE['key'] and str(STATE['key'])[3:].split('.')[0]}/revoke", headers=DASHBOARD
    )
    assert other.status_code == 404, "a developer must not revoke another company's key"
    assert dev.post("/dev/logout", headers=DASHBOARD).status_code == 200
    assert dev.get("/dev/account").status_code == 401


def check_developer_needs_the_header() -> None:
    forged = ANON.post("/dev/keys", json={"label": "forged", "ttl_seconds": None})
    assert forged.status_code in (401, 403)


CHECKS: list[tuple[str, Callable[[], None]]] = [
    ("landing page explains the service and offers sign-up", check_landing),
    ("developer page is served with a strict policy", check_developer_page),
    ("operator dashboard page is served and cannot be framed", check_dashboard_page),
    ("metrics need the operator credential and count requests", check_metrics),
    ("dashboard summary and paged customer list", check_summary_and_paging),
    ("operator creates a company and a one-hour key", check_create_company_and_key),
    ("the key serves a quote", check_key_serves_quotes),
    ("operator account signs in, reads, and signs out", check_operator_sign_in),
    ("command line: admin summary, customers and create-key", check_command_line_admin),
    (
        "command line: developer setup, then renewal after a replacement",
        check_command_line_developer_and_replacement,
    ),
    ("a revoked key stops at once, with its reason", check_revocation_stops_the_key),
    ("developer signs up, creates a key, and is kept to their own company", check_developer_account),
    ("a change from a developer without the dashboard header is refused", check_developer_needs_the_header),
]


def main() -> int:
    print(f"Checking the service at {BASE} (tag {TAG})")
    for name, check in CHECKS:
        try:
            check()
            RESULTS.append((name, True, ""))
            print(f"PASS  {name}")
        except (AssertionError, KeyError, ValueError, httpx.HTTPError, subprocess.SubprocessError) as problem:
            RESULTS.append((name, False, str(problem)))
            print(f"FAIL  {name}\n      {problem}")
    failed = [name for name, ok, _ in RESULTS if not ok]
    print()
    print(f"{len(RESULTS) - len(failed)} of {len(RESULTS)} feature checks passed")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
