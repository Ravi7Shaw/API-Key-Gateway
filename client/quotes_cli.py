#!/usr/bin/env python3
"""Command line for the quotes API, in two modes.

Developer mode uses the developer key saved on this computer. The key renews itself.

    python3 quotes_cli.py dev setup --api-key qk_...     save the key and run the checks
    python3 quotes_cli.py dev status                     is the key accepted, and when does it expire
    python3 quotes_cli.py dev quote [SYMBOL]             one billable quote
    python3 quotes_cli.py dev usage                      calls, what is left, amount in paise
    python3 quotes_cli.py dev rotate                     replace the key now

Admin mode uses the operator credential and the website address.

    python3 quotes_cli.py admin summary
    python3 quotes_cli.py admin customers
    python3 quotes_cli.py admin create-key ORG_ID [--label NAME] [--ttl 1h|1d|30d|none]
    python3 quotes_cli.py admin delete-key KEY_ID --replace [--overlap SECONDS]
    python3 quotes_cli.py admin delete-key KEY_ID --revoke

Where the settings come from, first match wins:
  website:     --website, then QUOTES_WEBSITE_URL, then mentor/website.json
  credential:  QUOTES_ADMIN_CREDENTIAL, then ~/.quotes-mentor/env.sh
  developer:   --config-dir (default ~/.quotes-client), written by `dev setup`

Nothing is asked interactively. A command either runs or says what is missing.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quotes_client import QuotesClient, QuotesError, store

HERE = Path(__file__).resolve().parent

TTL_SECONDS: dict[str, int | None] = {"1h": 3600, "1d": 86400, "30d": 2592000, "none": None}
OVERLAP_MIN, OVERLAP_MAX = 300, 3600
WEBSITE_HELP = "website address (default: QUOTES_WEBSITE_URL or mentor/website.json)"


class CliError(Exception):
    """A problem the person can fix. Printed as one line, exit code 1."""


def website_address(given: str | None) -> str:
    if given:
        return given.rstrip("/")
    if os.environ.get("QUOTES_WEBSITE_URL"):
        return os.environ["QUOTES_WEBSITE_URL"].rstrip("/")
    path = HERE.parent / "mentor" / "website.json"
    if path.exists():
        url = str(json.loads(path.read_text(encoding="utf-8")).get("website_url", "")).rstrip("/")
        if url:
            return url
    raise CliError("no website address. Pass --website, or set QUOTES_WEBSITE_URL.")


def admin_credential() -> str:
    if os.environ.get("QUOTES_ADMIN_CREDENTIAL"):
        return os.environ["QUOTES_ADMIN_CREDENTIAL"].strip()
    env_file = Path.home() / ".quotes-mentor" / "env.sh"
    if env_file.exists():
        match = re.search(r"QUOTES_ADMIN_CREDENTIAL='([^']+)'", env_file.read_text(encoding="utf-8"))
        if match:
            return match.group(1)
    raise CliError("no admin credential. Set QUOTES_ADMIN_CREDENTIAL, or run mentor/setup_mentor.py.")


def admin_request(
    base: str, credential: str, method: str, path: str, body: dict[str, Any] | None = None
) -> Any:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(
        base + path,
        data=data,
        method=method,
        headers={
            "X-Admin-Token": credential,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as answer:
            raw = answer.read()
    except urllib.error.HTTPError as failure:
        try:
            error = json.loads(failure.read().decode("utf-8")).get("error", {})
        except (ValueError, AttributeError):
            error = {}
        if failure.code == 401:
            raise CliError("the admin credential was refused. Check QUOTES_ADMIN_CREDENTIAL.") from failure
        raise CliError(
            f"{error.get('code', 'http_' + str(failure.code))}: {error.get('message', 'request failed')}"
        ) from failure
    except urllib.error.URLError as failure:
        raise CliError(f"the website could not be reached at {base}: {failure.reason}") from failure
    return json.loads(raw.decode("utf-8")) if raw else {}


def paise_to_inr(paise: int) -> str:
    return f"{paise / 100:,.2f} INR"


def print_key_line(key: dict[str, Any]) -> None:
    minutes: float | None = key.get("minutes_remaining")
    if key.get("expires_at") is None:
        expiry = "no expiry"
    elif minutes is not None and minutes <= 0:
        expiry = "expired"
    else:
        expiry = f"expires in {round(minutes or 0)} min ({key['expires_at']})"
    flag = "  replacement pending" if key.get("replacement_pending") else ""
    label = key.get("label") or "(no label)"
    print(f"    {key['key_id']}  {label:<16} {key['state']:<8} ...{key['last4']}  {expiry}{flag}")


# ---------- developer mode ----------


def run_dev(args: argparse.Namespace) -> int:
    config_dir = Path(getattr(args, "config_dir", store.DEFAULT_DIR))
    if args.action == "setup":
        if not args.api_key:
            raise CliError("dev setup needs --api-key qk_...")
        command = [
            sys.executable,
            str(HERE / "setup.py"),
            "--api-key",
            args.api_key,
            "--config-dir",
            str(config_dir),
        ]
        website = getattr(args, "website", None)
        if website:
            command += ["--base-url", website.rstrip("/")]
        return subprocess.run(command, cwd=str(HERE), check=False).returncode

    client = QuotesClient.from_config(config_dir, auto_refresh=True)
    if args.action == "status":
        status = client.key_status()
        print(f"key state:   {status['state']}")
        print(f"key id:      {status['key_id']}")
        print(f"expires at:  {status['expires_at'] or 'never'}")
        if status.get("replacement_requested"):
            print(
                "note:        the website asked for this key to be replaced; "
                "it renews itself on the next call"
            )
        return 0
    if args.action == "quote":
        quote = client.quote(args.symbol)
        where = f"{quote['symbol']} on {quote['exchange']}"
        print(f"{where}: {quote['price']} {quote['currency']}")
        print(f"request id:  {quote['request_id']}")
        return 0
    if args.action == "usage":
        usage = client.usage()
        print(f"plan:        {usage['plan']['name']}")
        print(f"used:        {usage['used']} of {usage['plan']['monthly_quota']} this month")
        print(f"remaining:   {usage['remaining']}")
        print(f"amount:      {usage['amount_paise']} paise ({paise_to_inr(usage['amount_paise'])})")
        return 0
    if args.action == "watch":
        client = QuotesClient.from_config(config_dir, auto_refresh=True)
        deadline = time.monotonic() + args.duration if args.duration else None
        previous = client.api_key
        while True:
            client.key_status()  # the server's notice makes the client renew the key by itself
            current = client.api_key
            key_id = current[3:].split(".", 1)[0]
            stamp = datetime.now(UTC).strftime("%H:%M:%S")
            if current != previous:
                print(f"{stamp}  renewed: now using key {key_id}")
            else:
                print(f"{stamp}  key {key_id} is current")
            previous = current
            if deadline is not None and time.monotonic() >= deadline:
                return 0
            time.sleep(args.every)
    if args.action == "rotate":
        body = client.rotate_key()
        print(f"rotated. the new key is saved to {config_dir / 'config.json'}")
        print(f"expires at:  {body.get('expires_at') or 'never'}")
        return 0
    raise CliError(f"unknown developer command {args.action}")


# ---------- admin mode ----------


def run_admin(args: argparse.Namespace) -> int:
    base = website_address(getattr(args, "website", None))
    credential = admin_credential()
    if args.action == "summary":
        summary = admin_request(base, credential, "GET", "/admin/dashboard/summary")
        print(f"period:                     {summary['period']}")
        print(f"customers:                  {summary['organisations']}")
        print(
            f"live keys:                  {summary['keys_live']} (active {summary['keys_active']}, "
            f"being replaced {summary['keys_replacing']})"
        )
        print(f"revoked keys:               {summary['keys_revoked']}")
        print(f"expire within 60 minutes:   {summary['keys_expiring_within_hour']}")
        print(f"calls this month:           {summary['calls_this_period']}")
        print(f"amount this month:          {paise_to_inr(summary['amount_paise_this_period'])}")
        return 0
    if args.action == "customers":
        shown: list[dict[str, Any]] = []
        offset = 0
        term = urllib.parse.quote(args.search)
        while len(shown) < args.limit:
            page = admin_request(
                base, credential, "GET", f"/admin/dashboard/customers?limit=100&offset={offset}&search={term}"
            )
            shown.extend(page["customers"])
            offset += 100
            if not page["customers"] or offset >= page["total"]:
                break
        for customer in shown[: args.limit]:
            print(f"{customer['name']}  [{customer['id']}]")
            print(
                f"    plan {customer['plan']}, keys {customer['keys_live']} live of "
                f"{customer['keys_total']}, "
                f"calls {customer['calls_this_period']}, {paise_to_inr(customer['amount_paise_this_period'])}"
            )
            for key in customer["keys"]:
                print_key_line(key)
        print(f"{min(len(shown), args.limit)} customers shown")
        return 0
    if args.action == "create-key":
        body: dict[str, Any] = {"org_id": args.org_id, "label": args.label, "managed": args.ttl != "none"}
        seconds = TTL_SECONDS[args.ttl]
        if seconds is not None:
            body["ttl_seconds"] = seconds
        created = admin_request(base, credential, "POST", "/admin/keys", body)
        print("new key (shown once, give it to the customer now):")
        print(created["api_key"])
        print(f"key id:      {created['key_id']}")
        print(f"expires at:  {created.get('expires_at') or 'never'}")
        return 0
    if args.action == "delete-key":
        if args.replace == args.revoke:
            raise CliError(
                "choose one: --replace (keep working for the overlap, then the holder's client renews) "
                "or --revoke (stops now)"
            )
        if args.replace:
            if not OVERLAP_MIN <= args.overlap <= OVERLAP_MAX:
                raise CliError(f"--overlap must be between {OVERLAP_MIN} and {OVERLAP_MAX} seconds")
            result = admin_request(
                base,
                credential,
                "POST",
                f"/admin/keys/{args.key_id}/delete",
                {"replace": True, "overlap_seconds": args.overlap},
            )
            print(f"replacement requested for {result['key_id']}.")
            print(
                f"the old key stops at {result['old_key_retires_at']}; "
                "the holder's client creates the new key."
            )
        else:
            result = admin_request(
                base, credential, "POST", f"/admin/keys/{args.key_id}/delete", {"replace": False}
            )
            print(f"key {result['key_id']} revoked. It stops working now.")
        return 0
    raise CliError(f"unknown admin command {args.action}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="quotes_cli.py", description="Quotes API command line.")
    modes = parser.add_subparsers(dest="mode", required=True)

    # Options that may follow the command name, as in `dev setup --api-key ... --config-dir ...`.
    # SUPPRESS keeps a value given before the command name from being replaced by a default after it.
    dev_common = argparse.ArgumentParser(add_help=False)
    dev_common.add_argument("--config-dir", default=argparse.SUPPRESS, help="where the developer key is kept")
    dev_common.add_argument("--website", default=argparse.SUPPRESS, help=WEBSITE_HELP)
    admin_common = argparse.ArgumentParser(add_help=False)
    admin_common.add_argument("--website", default=argparse.SUPPRESS, help=WEBSITE_HELP)

    dev = modes.add_parser("dev", parents=[dev_common], help="developer mode: your saved key")
    dev_actions = dev.add_subparsers(dest="action", required=True)
    setup = dev_actions.add_parser("setup", parents=[dev_common], help="save a key and run the checks")
    setup.add_argument("--api-key")
    dev_actions.add_parser(
        "status", parents=[dev_common], help="is the key accepted, and when does it expire"
    )
    quote = dev_actions.add_parser("quote", parents=[dev_common], help="one billable quote")
    quote.add_argument("symbol", nargs="?", default=None)
    dev_actions.add_parser("usage", parents=[dev_common], help="calls, what is left, amount in paise")
    dev_actions.add_parser("rotate", parents=[dev_common], help="replace the key now")
    watch = dev_actions.add_parser("watch", parents=[dev_common], help="check the key every few seconds")
    watch.add_argument("--every", type=int, default=15, help="seconds between checks")
    watch.add_argument("--for", dest="duration", type=int, default=0, help="stop after this many seconds")

    admin = modes.add_parser(
        "admin", parents=[admin_common], help="admin mode: operator credential and website"
    )
    admin_actions = admin.add_subparsers(dest="action", required=True)
    admin_actions.add_parser("summary", parents=[admin_common], help="the headline numbers")
    customers = admin_actions.add_parser(
        "customers", parents=[admin_common], help="customers and key expiry times"
    )
    customers.add_argument("--limit", type=int, default=200)
    customers.add_argument("--search", default="", help="only customers whose name contains this text")
    create = admin_actions.add_parser(
        "create-key", parents=[admin_common], help="create a key for a customer"
    )
    create.add_argument("org_id")
    create.add_argument("--label", default="cli")
    create.add_argument("--ttl", choices=sorted(TTL_SECONDS), default="1h")
    delete = admin_actions.add_parser("delete-key", parents=[admin_common], help="delete a key")
    delete.add_argument("key_id")
    delete.add_argument(
        "--replace", action="store_true", help="keep the key for the overlap, then replace it"
    )
    delete.add_argument("--revoke", action="store_true", help="stop the key now")
    delete.add_argument("--overlap", type=int, default=900, help="overlap in seconds for --replace")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.mode == "dev":
            return run_dev(args)
        return run_admin(args)
    except CliError as problem:
        print(f"error: {problem}", file=sys.stderr)
        return 1
    except QuotesError as refusal:
        print(f"error: {refusal}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
