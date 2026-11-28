"""The three contract endpoints the client's tests call, plus the auth rules around them."""

import httpx
from conftest import ADMIN_TOKEN, Cluster, new_key, new_org, query


def test_quote_with_a_key_returns_a_quote_and_records_usage(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "pro")
    key = new_key(admin, org)["api_key"]
    ok = httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {key}"})
    assert ok.status_code == 200
    body = ok.json()
    assert {"symbol", "exchange", "currency", "price", "bid", "ask", "volume", "as_of", "request_id"} <= set(
        body
    )
    assert body["bid"] < body["price"] < body["ask"]
    assert "Server-Timing" in ok.headers and "admit;dur=" in ok.headers["Server-Timing"]
    rows = query(
        "SELECT count(*), sum(amount_paise), min(unit_price_paise) FROM usage_events WHERE org_id = %s", org
    )
    assert rows[0] == (1, 50, 50)


def test_unknown_symbol_is_not_billed(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "pro")
    key = new_key(admin, org)["api_key"]
    before = query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0]
    response = httpx.get(
        cluster.url(1) + "/v1/quote?symbol=NOSUCHSYMBOLX", headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "symbol_not_found"
    after = query("SELECT count(*) FROM usage_events WHERE org_id = %s", org)[0][0]
    assert before == after
    usage = httpx.get(cluster.url(1) + "/usage", headers={"Authorization": f"Bearer {key}"}).json()
    assert usage["used"] == 0


def test_key_must_be_in_a_header_not_the_query_string(cluster: Cluster, admin: httpx.Client) -> None:
    key = new_key(admin, new_org(admin, "pro"))["api_key"]
    response = httpx.get(cluster.url(0) + f"/v1/quote?api_key={key}")
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "invalid_key"


def test_bad_credentials_get_one_identical_answer(cluster: Cluster, admin: httpx.Client) -> None:
    unknown = "qk_zzzzzzzzzzzz.Zr3" + "A" * 40
    real = new_key(admin, new_org(admin, "pro"))["api_key"]
    wrong_secret = real[:-1] + ("A" if real[-1] != "A" else "B")
    answers = []
    for raw in (unknown, wrong_secret, "garbage"):
        r = httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {raw}"})
        answers.append((r.status_code, r.json()["error"]["code"]))
    assert set(answers) == {(401, "invalid_key")}


def test_registration_creates_an_org_and_a_key_that_works(cluster: Cluster, admin: httpx.Client) -> None:
    created = admin.post("/admin/keys", json={"org_name": "Register Co", "plan": "free", "label": "first"})
    assert created.status_code == 201
    data = created.json()
    assert (
        data["api_key"].startswith("qk_")
        and data["state"] == "active"
        and data["last4"] == data["api_key"][-4:]
    )
    ok = httpx.get(cluster.url(2) + "/v1/quote", headers={"Authorization": f"Bearer {data['api_key']}"})
    assert ok.status_code == 200


def test_admin_endpoints_refuse_a_wrong_token(cluster: Cluster) -> None:
    response = httpx.post(
        cluster.url(0) + "/admin/orgs",
        json={"name": "x", "plan": "pro"},
        headers={"X-Admin-Token": "not-the-token"},
    )
    assert response.status_code == 401
    assert ADMIN_TOKEN != "not-the-token"


def test_usage_reports_remaining_and_amount_in_paise(cluster: Cluster, admin: httpx.Client) -> None:
    org = new_org(admin, "pro")
    key = new_key(admin, org)["api_key"]
    for _ in range(3):
        httpx.get(cluster.url(0) + "/v1/quote", headers={"Authorization": f"Bearer {key}"})
    usage = httpx.get(cluster.url(1) + "/usage", headers={"Authorization": f"Bearer {key}"}).json()
    assert usage["used"] == 3
    assert usage["amount_paise"] == 150
    assert usage["remaining"] == 1_000_000 - 3
    assert usage["currency"] == "INR"
