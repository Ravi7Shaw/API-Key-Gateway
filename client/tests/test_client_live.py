"""Client behaviour against the running service. Set QUOTES_API_KEY and QUOTES_BASE_URL to run them.

These are the other half of the check: the same client, the real server, real billing.
"""

from __future__ import annotations

import os

import pytest
from quotes_client import QuotesClient, QuotesError

KEY = os.environ.get("QUOTES_API_KEY", "")
BASE = os.environ.get("QUOTES_BASE_URL", "http://127.0.0.1:8080")

pytestmark = pytest.mark.skipif(not KEY, reason="QUOTES_API_KEY is not set; live checks skipped")


@pytest.fixture
def client() -> QuotesClient:
    return QuotesClient(BASE, KEY)


def test_the_key_is_accepted_and_active(client: QuotesClient) -> None:
    status = client.key_status()
    assert status["state"] == "active"


def test_a_quote_has_the_documented_fields(client: QuotesClient) -> None:
    quote = client.quote()
    assert {"symbol", "exchange", "currency", "price", "bid", "ask", "volume", "as_of"} <= set(quote)
    assert quote["bid"] < quote["price"] < quote["ask"]


def test_usage_rises_by_exactly_the_calls_made(client: QuotesClient) -> None:
    before = int(client.usage()["used"])
    client.quote()
    client.quote()
    after = int(client.usage()["used"])
    assert after - before == 2


def test_a_retry_with_the_same_idempotency_key_is_billed_once(client: QuotesClient) -> None:
    before = int(client.usage()["used"])
    key = QuotesClient.new_idempotency_key()
    first = client.quote(idempotency_key=key)
    second = client.quote(idempotency_key=key)
    assert second["_replayed"] is True
    assert first["request_id"] == second["request_id"]
    assert int(client.usage()["used"]) - before == 1


def test_an_unknown_symbol_is_not_billed(client: QuotesClient) -> None:
    before = int(client.usage()["used"])
    with pytest.raises(QuotesError) as refused:
        client.quote("NOSUCHSYMBOLX")
    assert refused.value.code == "symbol_not_found"
    assert int(client.usage()["used"]) == before


def test_the_amount_is_whole_paise(client: QuotesClient) -> None:
    usage = client.usage()
    assert isinstance(usage["amount_paise"], int)
    assert usage["amount_paise"] == usage["used"] * usage["plan"]["price_per_call_paise"]
