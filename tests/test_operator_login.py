"""Operator sign-in, operator accounts, and the paged, searchable customer list (design 12)."""

from __future__ import annotations

import uuid

import httpx
from conftest import ADMIN_TOKEN, Cluster, new_org

DASHBOARD = {"X-Requested-With": "dashboard"}
PASSWORD = "correct horse battery"


def _operator(admin: httpx.Client, password: str | None = PASSWORD) -> str:
    email = f"op-{uuid.uuid4().hex[:10]}@example.com"
    body: dict[str, str] = {"email": email}
    if password is not None:
        body["password"] = password
    response = admin.post("/admin/operators", json=body)
    assert response.status_code == 201, response.text
    return email


def _signed_in(cluster: Cluster, email: str, password: str = PASSWORD) -> httpx.Client:
    client = httpx.Client(base_url=cluster.url(0), timeout=30)
    response = client.post("/admin/login", headers=DASHBOARD, json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return client


def test_an_operator_signs_in_and_the_session_opens_the_dashboard(
    cluster: Cluster, admin: httpx.Client
) -> None:
    email = _operator(admin)
    client = httpx.Client(base_url=cluster.url(0), timeout=30)
    login = client.post(
        "/admin/login", headers=DASHBOARD, json={"email": email.upper(), "password": PASSWORD}
    )
    assert login.status_code == 200, login.text
    cookie = login.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie, (
        "the session cookie cannot be read by scripts"
    )
    assert client.get("/admin/session").json()["email"] == email
    assert client.get("/admin/dashboard/summary").status_code == 200
    assert client.get("/admin/dashboard/customers?limit=5").json()["total"] >= 1


def test_a_wrong_password_is_refused_and_the_email_locks_after_five_failures(
    cluster: Cluster, admin: httpx.Client
) -> None:
    email = _operator(admin)
    client = httpx.Client(base_url=cluster.url(1), timeout=30)
    for _ in range(5):
        refused = client.post(
            "/admin/login", headers=DASHBOARD, json={"email": email, "password": "wrong-password-1"}
        )
        assert refused.status_code == 401 and refused.json()["error"]["code"] == "invalid_login"
    locked = client.post("/admin/login", headers=DASHBOARD, json={"email": email, "password": PASSWORD})
    assert locked.status_code == 429, "even the right password is refused while locked"
    assert locked.json()["error"]["code"] == "login_locked"
    assert locked.headers["Retry-After"] == "900"


def test_an_unknown_email_gets_the_same_answer_as_a_wrong_password(cluster: Cluster) -> None:
    client = httpx.Client(base_url=cluster.url(0), timeout=30)
    response = client.post(
        "/admin/login",
        headers=DASHBOARD,
        json={"email": f"nobody-{uuid.uuid4().hex[:6]}@example.com", "password": "x"},
    )
    assert response.status_code == 401 and response.json()["error"]["code"] == "invalid_login"


def test_a_request_from_another_site_cannot_change_anything(cluster: Cluster, admin: httpx.Client) -> None:
    email = _operator(admin)
    signed_in = _signed_in(cluster, email)
    org = new_org(admin, "pro", "Forgery test org")
    forged = signed_in.post("/admin/keys", json={"org_id": org, "label": "forged"})
    assert forged.status_code == 403 and forged.json()["error"]["code"] == "csrf_refused"
    genuine = signed_in.post("/admin/keys", headers=DASHBOARD, json={"org_id": org, "label": "genuine"})
    assert genuine.status_code == 201, genuine.text


def test_signing_out_ends_the_session_everywhere(cluster: Cluster, admin: httpx.Client) -> None:
    email = _operator(admin)
    client = _signed_in(cluster, email)
    assert client.post("/admin/logout", headers=DASHBOARD).status_code == 200
    assert client.get("/admin/session").status_code == 401
    assert client.get("/admin/dashboard/summary").status_code == 401


def test_without_a_session_or_a_token_nothing_is_shown(cluster: Cluster) -> None:
    client = httpx.Client(base_url=cluster.url(2), timeout=30)
    assert client.get("/admin/session").status_code == 401
    assert client.get("/admin/dashboard/customers").status_code == 401


def test_operator_accounts_refuse_duplicates_and_bad_addresses(admin: httpx.Client) -> None:
    email = _operator(admin)
    duplicate = admin.post("/admin/operators", json={"email": email, "password": PASSWORD})
    assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "operator_exists"
    bad = admin.post("/admin/operators", json={"email": "not-an-address", "password": PASSWORD})
    assert bad.status_code == 422
    short = admin.post("/admin/operators", json={"email": "short@example.com", "password": "short"})
    assert short.status_code == 422, "passwords must be at least 12 characters"


def test_a_generated_password_is_shown_once_and_signs_in(cluster: Cluster, admin: httpx.Client) -> None:
    email = f"gen-{uuid.uuid4().hex[:8]}@example.com"
    created = admin.post("/admin/operators", json={"email": email})
    assert created.status_code == 201
    password = created.json()["password"]
    assert len(password) >= 12
    _signed_in(cluster, email, password)
    assert "password" not in admin.get("/admin/dashboard/summary").json()


def test_the_customer_list_is_paged_and_searchable_and_literal(cluster: Cluster, admin: httpx.Client) -> None:
    tag = uuid.uuid4().hex[:8]
    for name in (f"Pager Alpha {tag}", f"Pager Beta {tag}"):
        new_org(admin, "free", name)
    first = admin.get("/admin/dashboard/customers", params={"limit": 1, "offset": 0}).json()
    second = admin.get("/admin/dashboard/customers", params={"limit": 1, "offset": 1}).json()
    assert len(first["customers"]) == 1 and len(second["customers"]) == 1
    assert first["customers"][0]["id"] != second["customers"][0]["id"]
    assert first["total"] >= 2
    found = admin.get("/admin/dashboard/customers", params={"search": tag, "limit": 100}).json()
    assert found["total"] == 2 and all(tag in c["name"] for c in found["customers"])
    literal = admin.get("/admin/dashboard/customers", params={"search": "%", "limit": 100}).json()
    assert literal["total"] == 0, "% is matched as a plain character, not as a wildcard"
    too_big = admin.get("/admin/dashboard/customers", params={"limit": 101})
    assert too_big.status_code == 422


def test_the_dashboard_still_accepts_the_operator_token(cluster: Cluster) -> None:
    response = httpx.get(
        cluster.url(0) + "/admin/dashboard/customers",
        headers={"X-Admin-Token": ADMIN_TOKEN},
        params={"limit": 1},
    )
    assert response.status_code == 200
