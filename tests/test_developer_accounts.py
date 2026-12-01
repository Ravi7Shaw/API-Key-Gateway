"""Developer accounts: sign-up, sign-in, their own keys, and what they must not see (design 12, 20)."""

from __future__ import annotations

import uuid

import httpx
from conftest import Cluster, new_org

DASHBOARD = {"X-Requested-With": "dashboard"}
PASSWORD = "correct horse battery"


def _email() -> str:
    return f"dev-{uuid.uuid4().hex[:10]}@example.com"


def _signup(cluster: Cluster, company: str = "Test Traders Ltd") -> tuple[httpx.Client, str]:
    client = httpx.Client(base_url=cluster.url(0), timeout=30)
    email = _email()
    response = client.post(
        "/dev/signup", headers=DASHBOARD, json={"company": company, "email": email, "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    return client, response.json()["org_id"]


def test_signing_up_creates_a_company_on_the_free_plan_and_opens_the_account(cluster: Cluster) -> None:
    client, org = _signup(cluster, "Signup Co")
    session = client.get("/dev/session").json()
    assert session["company"] == "Signup Co" and session["org_id"] == org
    account = client.get("/dev/account").json()
    assert account["plan"]["name"] == "free"
    assert account["usage"]["used"] == 0 and account["keys"] == []


def test_the_same_email_cannot_sign_up_twice(cluster: Cluster) -> None:
    email = _email()
    client = httpx.Client(base_url=cluster.url(1), timeout=30)
    body = {"company": "Twice Ltd", "email": email, "password": PASSWORD}
    assert client.post("/dev/signup", headers=DASHBOARD, json=body).status_code == 201
    again = client.post("/dev/signup", headers=DASHBOARD, json=body)
    assert again.status_code == 409 and again.json()["error"]["code"] == "email_taken"


def test_a_developer_signs_in_and_a_wrong_password_is_refused(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "free", "Login Co")
    email = _email()
    admin.post(
        "/admin/developers", json={"email": email, "org_id": org, "password": PASSWORD}
    ).raise_for_status()
    client = httpx.Client(base_url=cluster.url(2), timeout=30)
    wrong = client.post(
        "/dev/login", headers=DASHBOARD, json={"email": email, "password": "wrong-password-1"}
    )
    assert wrong.status_code == 401 and wrong.json()["error"]["code"] == "invalid_login"
    right = client.post("/dev/login", headers=DASHBOARD, json={"email": email, "password": PASSWORD})
    assert right.status_code == 200
    assert client.get("/dev/session").json()["org_id"] == org


def test_a_developer_creates_a_key_that_works_and_sees_it_with_its_expiry(cluster: Cluster) -> None:
    client, _ = _signup(cluster)
    created = client.post("/dev/keys", headers=DASHBOARD, json={"label": "app", "ttl_seconds": 3600})
    assert created.status_code == 201, created.text
    key = created.json()["api_key"]
    served = httpx.get(cluster.url(1) + "/v1/quote", headers={"Authorization": f"Bearer {key}"})
    assert served.status_code == 200, served.text
    listed = client.get("/dev/account").json()["keys"]
    mine = next(k for k in listed if k["label"] == "app")
    assert 55 <= mine["minutes_remaining"] <= 60.5
    assert "api_key" not in str(listed), "the account page never shows a secret again"


def test_a_developer_cannot_revoke_or_see_another_companys_key(cluster: Cluster, admin: httpx.Client) -> None:
    client, _ = _signup(cluster, "Mine Ltd")
    other_org = new_org(admin, "free", "Someone Else Ltd")
    other = admin.post("/admin/keys", json={"org_id": other_org, "label": "theirs", "managed": False}).json()
    refused = client.post(f"/dev/keys/{other['key_id']}/revoke", headers=DASHBOARD)
    assert refused.status_code == 404
    still = httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {other['api_key']}"})
    assert still.status_code == 200, "the other company's key was not touched"
    assert "theirs" not in str(client.get("/dev/account").json())


def test_a_developer_revokes_their_own_key(cluster: Cluster) -> None:
    client, _ = _signup(cluster)
    key = client.post("/dev/keys", headers=DASHBOARD, json={"label": "gone", "ttl_seconds": None}).json()
    revoked = client.post(f"/dev/keys/{key['key_id']}/revoke", headers=DASHBOARD)
    assert revoked.status_code == 200
    refused = httpx.get(cluster.url(2) + "/v1/quote", headers={"Authorization": f"Bearer {key['api_key']}"})
    assert refused.status_code == 401 and refused.json()["error"]["code"] == "key_revoked"


def test_a_developer_cannot_make_a_change_from_another_site(cluster: Cluster) -> None:
    client, _ = _signup(cluster)
    forged = client.post("/dev/keys", json={"label": "forged", "ttl_seconds": None})
    assert forged.status_code == 403 and forged.json()["error"]["code"] == "csrf_refused"


def test_a_developer_is_limited_to_ten_live_keys_and_to_the_allowed_expiries(cluster: Cluster) -> None:
    client, _ = _signup(cluster)
    for index in range(10):
        response = client.post(
            "/dev/keys", headers=DASHBOARD, json={"label": f"k{index}", "ttl_seconds": None}
        )
        assert response.status_code == 201, response.text
    eleventh = client.post("/dev/keys", headers=DASHBOARD, json={"label": "k10", "ttl_seconds": None})
    assert eleventh.status_code == 409 and eleventh.json()["error"]["code"] == "too_many_live_keys"
    odd = client.post("/dev/keys", headers=DASHBOARD, json={"label": "odd", "ttl_seconds": 1234})
    assert odd.status_code == 422 and odd.json()["error"]["code"] == "invalid_ttl"


def test_signing_out_ends_the_developer_session(cluster: Cluster) -> None:
    client, _ = _signup(cluster)
    assert client.post("/dev/logout", headers=DASHBOARD).status_code == 200
    assert client.get("/dev/account").status_code == 401


def test_the_landing_page_describes_the_service_and_offers_sign_up_and_sign_in(cluster: Cluster) -> None:
    page = httpx.get(cluster.url(0) + "/")
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "Create a developer account" in page.text and "Sign in" in page.text
    assert "50 paise" in page.text
    developer_page = httpx.get(cluster.url(0) + "/dev")
    assert developer_page.status_code == 200 and "developer account" in developer_page.text
    assert "script-src 'self'" in developer_page.headers["content-security-policy"]
