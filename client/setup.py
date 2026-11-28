"""Set up the quotes API client and check that it works.

Usage:
    python setup.py --api-key qk_...          save the key, run the checks, show when the key expires
    python setup.py                           use the saved key (or prompt for one, hidden)
    python setup.py --rotate                  replace the saved key with a new one before it expires

The key is saved to ~/.quotes-client/config.json with owner-only permissions. It is never printed.
The checks spend at most two billable calls. The exit code is 0 only if every check passes.
"""

from __future__ import annotations

import argparse
import getpass
import os
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from quotes_client import QuotesClient, QuotesError, store
from quotes_client.client import is_well_formed_key

DEFAULT_BASE_URL = "http://127.0.0.1:8080"
CONFIG_DIR = Path.home() / ".quotes-client"


@dataclass
class Outcome:
    name: str
    passed: bool
    detail: str


def save_config(base_url: str, api_key: str, config_dir: Path) -> Path:
    return store.save(base_url, api_key, config_dir)


def load_config(config_dir: Path) -> dict[str, str] | None:
    return store.load(config_dir)


def minutes_until(stamp: str | None) -> float | None:
    if not stamp:
        return None
    expires = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (expires - datetime.now(UTC)).total_seconds() / 60


def run_checks(client: QuotesClient, base_url: str) -> list[Outcome]:
    outcomes: list[Outcome] = []
    charged = 0
    baseline = 0

    def check(name: str, action: Callable[[], str]) -> None:
        try:
            outcomes.append(Outcome(name, True, action()))
        except (QuotesError, AssertionError, KeyError, TypeError, ValueError) as failure:
            outcomes.append(Outcome(name, False, str(failure)))

    def reachable() -> str:
        with urllib.request.urlopen(f"{base_url}/healthz", timeout=10) as answer:
            assert answer.status == 200, f"status {answer.status}"
        return f"{base_url} answered"

    def key_accepted() -> str:
        status = client.key_status()
        assert status["state"] == "active", f"key state is {status['state']}"
        return f"key belongs to {status['org_id']} and is active"

    def usage_before() -> str:
        nonlocal baseline
        baseline = int(client.usage()["used"])
        return f"{baseline} calls already recorded this month"

    def quote_served() -> str:
        nonlocal charged
        quote = client.quote()
        charged += 1
        assert quote["price"] > 0, "price is not positive"
        assert quote["bid"] < quote["ask"], "bid is not below ask"
        return f"{quote['symbol']} on {quote['exchange']} at {quote['price']} {quote['currency']}"

    def idempotent_retry_not_billed() -> str:
        nonlocal charged
        key = QuotesClient.new_idempotency_key()
        first = client.quote(idempotency_key=key)
        second = client.quote(idempotency_key=key)
        charged += 1
        assert second["_replayed"] is True, "the retry was not recognised as a replay"
        assert first["request_id"] == second["request_id"], "the replay returned a different response"
        return "a retry with the same key returned the stored response and was billed once"

    def usage_matches_calls() -> str:
        after = int(client.usage()["used"])
        assert after - baseline == charged, f"usage rose by {after - baseline}, calls made: {charged}"
        return f"usage rose by exactly {charged} for {charged} billable calls"

    def amount_is_paise() -> str:
        usage = client.usage()
        price = int(usage["plan"]["price_per_call_paise"])
        expected = int(usage["used"]) * price
        assert int(usage["amount_paise"]) == expected, "amount does not equal calls times price"
        return (
            f"{usage['amount_paise']} paise for {usage['used']} calls at {price} paise each, "
            f"currency {usage['currency']}"
        )

    def wrong_key_refused() -> str:
        other = QuotesClient(base_url, "qk_zzzzzzzzzzzz." + "A" * 43)
        try:
            other.quote()
        except QuotesError as refusal:
            assert refusal.code == "invalid_key", f"got {refusal.code}"
            return "a well-formed but unknown key gets invalid_key"
        raise AssertionError("an unknown key was accepted")

    def malformed_key_refused_locally() -> str:
        try:
            QuotesClient(base_url, "not-a-key")
        except QuotesError as refusal:
            assert refusal.status == 0, "a malformed key should not reach the network"
            return "a malformed key is refused before any request is sent"
        raise AssertionError("a malformed key was accepted")

    check("service reachable", reachable)
    check("key accepted", key_accepted)
    check("usage before checks", usage_before)
    check("quote served", quote_served)
    check("idempotent retry billed once", idempotent_retry_not_billed)
    check("usage matches calls", usage_matches_calls)
    check("amount in paise", amount_is_paise)
    check("unknown key refused", wrong_key_refused)
    check("malformed key refused locally", malformed_key_refused_locally)
    return outcomes


def print_expiry(client: QuotesClient) -> None:
    status = client.key_status()
    stamp = status.get("expires_at")
    if not stamp:
        print("This key does not expire.")
        return
    remaining = minutes_until(str(stamp))
    print(f"This key expires at {stamp}, in about {int(remaining or 0)} minutes.")
    print("Before it expires, run:  python setup.py --rotate")


def print_save_instructions() -> None:
    print()
    print("To use the key in your terminal, store it in an environment variable.")
    print("Paste your key where it says <your key>. Do not share the command.")
    print()
    print('  Linux or macOS (bash or zsh):   export QUOTES_API_KEY="<your key>"')
    print('  Windows (PowerShell):           $env:QUOTES_API_KEY = "<your key>"')
    print()
    print('Your code then reads it with:  os.environ["QUOTES_API_KEY"]')


def main() -> int:
    parser = argparse.ArgumentParser(description="Set up and verify the quotes API client.")
    parser.add_argument("--api-key", help="the key you were given (qk_...)")
    parser.add_argument("--base-url", default=os.environ.get("QUOTES_BASE_URL"))
    parser.add_argument("--config-dir", type=Path, default=CONFIG_DIR)
    parser.add_argument("--rotate", action="store_true", help="replace the saved key with a new one")
    args = parser.parse_args()

    saved = load_config(args.config_dir)
    base_url = (args.base_url or (saved or {}).get("base_url") or DEFAULT_BASE_URL).rstrip("/")

    if args.rotate:
        if saved is None:
            print("FAIL  there is no saved key to rotate. Run setup with --api-key first.")
            return 1
        client = QuotesClient(base_url, saved["api_key"], auto_refresh=True)
        client.rotate_key()
        save_config(base_url, client.api_key, args.config_dir)
        print("Rotated. The new key is saved; the old key keeps working for a short overlap.")
        print_expiry(QuotesClient(base_url, client.api_key))
        return 0

    api_key = (args.api_key or (saved or {}).get("api_key") or getpass.getpass("API key (hidden): ")).strip()
    if not is_well_formed_key(api_key):
        print("FAIL  the key is not in the expected format (qk_<12 characters>.<43 characters>)")
        return 1

    config_path = save_config(base_url, api_key, args.config_dir)
    print(f"Saved your settings to {config_path} (owner-only permissions). The key is not shown.")
    print(f"Checking the service at {base_url}")

    def keep_new_key(new_key: str) -> None:
        save_config(base_url, new_key, args.config_dir)

    client = QuotesClient(base_url, api_key, auto_refresh=True, on_rotate=keep_new_key)
    outcomes = run_checks(client, base_url)
    width = max(len(o.name) for o in outcomes)
    for outcome in outcomes:
        label = "PASS" if outcome.passed else "FAIL"
        print(f"{label}  {outcome.name.ljust(width)}  {outcome.detail}")
    failed = [o for o in outcomes if not o.passed]
    print()
    if failed:
        print(f"{len(failed)} of {len(outcomes)} checks failed. Send this output to the service provider.")
        return 1
    print(f"All {len(outcomes)} checks passed. Your client is ready to use.")
    print_expiry(QuotesClient(base_url, api_key))
    print_save_instructions()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
