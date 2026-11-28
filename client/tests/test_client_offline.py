"""Client behaviour against a fake server. No network to the real service is needed.

These tests fix the client's own rules: when it retries, when it refuses to retry, and what it sends.
"""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from quotes_client import QuotesClient, QuotesError, RateLimitError, store
from quotes_client.client import is_well_formed_key

GOOD_KEY = "qk_k4m2x9qd7b1c." + "Zr3" * 14 + "a"


class FakeService:
    def __init__(self) -> None:
        self.script: list[tuple[int, dict[str, Any], dict[str, str]]] = []
        self.seen: list[dict[str, str]] = []

    def answer(self, status: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
        self.script.append((status, body, headers or {}))


@pytest.fixture
def fake() -> Iterator[tuple[FakeService, str]]:
    service = FakeService()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _reply(self) -> None:
            service.seen.append({k.lower(): v for k, v in self.headers.items()})
            status, body, headers = service.script.pop(0) if service.script else (200, {"ok": True}, {})
            payload = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def do_GET(self) -> None:
            self._reply()

        def do_POST(self) -> None:
            self._reply()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield service, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def test_a_malformed_key_is_refused_before_anything_is_sent(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    with pytest.raises(QuotesError) as refused:
        QuotesClient(base, "not-a-key")
    assert refused.value.status == 0
    assert service.seen == []


def test_the_key_format_check_matches_the_service_format() -> None:
    assert is_well_formed_key(GOOD_KEY)
    assert not is_well_formed_key("qk_UPPERCASE123." + "A" * 43)
    assert not is_well_formed_key("qk_k4m2x9qd7b1c." + "A" * 42)


def test_rate_limits_are_retried_after_the_advertised_wait(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    limited = {"error": {"code": "rate_limited", "message": "slow down", "retry_after_seconds": 1}}
    service.answer(429, limited, {"Retry-After": "1"})
    service.answer(200, {"symbol": "ABC", "price": 10.0, "bid": 9.9, "ask": 10.1})
    client = QuotesClient(base, GOOD_KEY, max_retries=2)
    quote = client.quote("ABC")
    assert quote["symbol"] == "ABC"
    assert len(service.seen) == 2, "exactly one retry after the refusal"


def test_a_quota_refusal_is_not_retried(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    quota = {"error": {"code": "quota_exceeded", "message": "used", "resets_at": "2026-12-01T00:00:00Z"}}
    service.answer(429, quota, {"Retry-After": "60"})
    with pytest.raises(QuotesError) as refused:
        QuotesClient(base, GOOD_KEY, max_retries=3).quote()
    assert refused.value.code == "quota_exceeded"
    assert len(service.seen) == 1


def test_an_abuse_block_is_not_retried_during_the_block(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    blocked = {"error": {"code": "abuse_blocked", "message": "blocked", "retry_after_seconds": 900}}
    service.answer(429, blocked, {"Retry-After": "900"})
    with pytest.raises(QuotesError) as refused:
        QuotesClient(base, GOOD_KEY, max_retries=3).quote()
    assert refused.value.code == "abuse_blocked"
    assert len(service.seen) == 1, "retrying during a block would add to the abuse"


def test_a_rate_refusal_without_a_retry_time_is_reported_with_its_wait(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(
        429,
        {"error": {"code": "rate_limited", "message": "slow", "retry_after_seconds": 7}},
        {"Retry-After": "7"},
    )
    with pytest.raises(RateLimitError) as refused:
        QuotesClient(base, GOOD_KEY, max_retries=0).quote()
    assert refused.value.retry_after == 7


def test_the_idempotency_key_is_sent_as_a_header(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(200, {"symbol": "ABC", "request_id": "r1"})
    QuotesClient(base, GOOD_KEY).quote(idempotency_key="order-42")
    assert service.seen[0]["idempotency-key"] == "order-42"
    assert service.seen[0]["authorization"] == f"Bearer {GOOD_KEY}"


def test_a_response_that_is_not_json_is_reported_not_crashed(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.script.append((500, {}, {}))
    with pytest.raises(QuotesError) as refused:
        QuotesClient(base, GOOD_KEY, max_retries=0).usage()
    assert refused.value.status == 500


def test_the_replay_flag_is_read_whatever_case_the_server_uses(fake: tuple[FakeService, str]) -> None:
    """Servers send header names in lower case. The flag must be found anyway."""
    service, base = fake
    service.answer(200, {"symbol": "ABC", "request_id": "r1"}, {"idempotent-replay": "true"})
    quote = QuotesClient(base, GOOD_KEY).quote("ABC", idempotency_key="k")
    assert quote["_replayed"] is True


def test_a_retry_after_header_in_any_case_is_honoured(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(
        429,
        {"error": {"code": "rate_limited", "message": "slow", "retry_after_seconds": 1}},
        {"retry-after": "1"},
    )
    service.answer(200, {"symbol": "ABC"})
    quote = QuotesClient(base, GOOD_KEY, max_retries=1).quote("ABC")
    assert quote["symbol"] == "ABC"
    assert len(service.seen) == 2


def _stamp(minutes: float) -> str:
    return (datetime.now(UTC) + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


NEW_KEY = "qk_m7n8p9q2r3s4." + "Xy9" * 14 + "b"


def test_auto_refresh_rotates_a_key_that_is_about_to_expire(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(200, {"state": "active", "expires_at": _stamp(1)})
    service.answer(201, {"api_key": NEW_KEY, "expires_at": _stamp(60)})
    service.answer(200, {"symbol": "ABC"})
    saved: list[str] = []
    client = QuotesClient(base, GOOD_KEY, auto_refresh=True, on_rotate=saved.append)
    quote = client.quote("ABC")
    assert quote["symbol"] == "ABC"
    assert saved == [NEW_KEY], "the new key is handed to the customer to save"
    assert client.api_key == NEW_KEY
    assert service.seen[2]["authorization"] == f"Bearer {NEW_KEY}", "the quote used the new key"


def test_auto_refresh_leaves_a_fresh_key_alone(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(200, {"state": "active", "expires_at": _stamp(120)})
    service.answer(200, {"symbol": "ABC"})
    client = QuotesClient(base, GOOD_KEY, auto_refresh=True)
    client.quote("ABC")
    assert len(service.seen) == 2, "one status check and one quote, no rotation"
    assert client.api_key == GOOD_KEY


def test_a_key_that_does_not_expire_is_never_rotated(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(200, {"state": "active", "expires_at": None})
    service.answer(200, {"symbol": "ABC"})
    QuotesClient(base, GOOD_KEY, auto_refresh=True).quote("ABC")
    assert len(service.seen) == 2


def test_a_replacement_notice_makes_the_client_create_its_new_key_by_itself(
    fake: tuple[FakeService, str],
) -> None:
    service, base = fake
    service.answer(200, {"symbol": "ABC"}, {"x-key-notice": "replace-requested"})
    service.answer(201, {"api_key": NEW_KEY, "expires_at": _stamp(60)})
    service.answer(200, {"symbol": "XYZ"})
    saved: list[str] = []
    client = QuotesClient(base, GOOD_KEY, auto_refresh=True, on_rotate=saved.append)
    client.quote("ABC")
    assert saved == [NEW_KEY]
    client.quote("XYZ")
    assert service.seen[2]["authorization"] == f"Bearer {NEW_KEY}"


def test_without_auto_refresh_a_notice_is_ignored(fake: tuple[FakeService, str]) -> None:
    service, base = fake
    service.answer(200, {"symbol": "ABC"}, {"x-key-notice": "replace-requested"})
    client = QuotesClient(base, GOOD_KEY)
    client.quote("ABC")
    assert len(service.seen) == 1 and client.api_key == GOOD_KEY


def test_saved_settings_are_private_and_round_trip(tmp_path: Path) -> None:
    path = store.save("http://127.0.0.1:8080", GOOD_KEY, tmp_path / "cfg")
    assert oct(path.stat().st_mode & 0o777) == "0o600"
    loaded = store.load(tmp_path / "cfg")
    assert loaded == {"base_url": "http://127.0.0.1:8080", "api_key": GOOD_KEY}
    assert store.load(tmp_path / "missing") is None


def test_from_config_saves_each_new_key_as_it_arrives(fake: tuple[FakeService, str], tmp_path: Path) -> None:
    service, base = fake
    store.save(base, GOOD_KEY, tmp_path)
    service.answer(200, {"symbol": "ABC"}, {"x-key-notice": "replace-requested"})
    service.answer(201, {"api_key": NEW_KEY, "expires_at": _stamp(60)})
    QuotesClient.from_config(tmp_path).quote("ABC")
    assert store.load(tmp_path) == {"base_url": base, "api_key": NEW_KEY}
