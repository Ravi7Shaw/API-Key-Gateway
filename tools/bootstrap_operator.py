"""Create an operator credential in Vault. Run by a person holding the operator policy, once per operator.

The credential is generated here, printed once, and only its SHA-256 digest is written to Vault.
Usage: VAULT_ADDR=... VAULT_TOKEN=... python tools/bootstrap_operator.py --label alice --days 365
"""

from __future__ import annotations

import argparse
import hashlib
import os
import secrets
from datetime import UTC, datetime, timedelta

import httpx


def main() -> None:
    parser = argparse.ArgumentParser(description="Create an operator credential in Vault.")
    parser.add_argument("--label", required=True)
    parser.add_argument("--days", type=int, default=365)
    parser.add_argument("--path", default="quotes-api/operators")
    parser.add_argument("--mount", default="kv")
    args = parser.parse_args()
    addr = os.environ.get("VAULT_ADDR", "http://127.0.0.1:8200").rstrip("/")
    token = os.environ.get("VAULT_TOKEN", "")
    if not token:
        raise SystemExit("VAULT_TOKEN must be set to a token with the operator policy")

    headers = {"X-Vault-Token": token}
    current = httpx.get(f"{addr}/v1/{args.mount}/data/{args.path}", headers=headers, timeout=10)
    entries: list[dict[str, str]] = []
    if current.status_code == 200:
        entries = list(current.json()["data"]["data"].get("entries", []))
    elif current.status_code != 404:
        raise SystemExit(f"Vault answered {current.status_code} while reading the operator entries")

    credential = "qop_" + secrets.token_urlsafe(32)
    expiry = (datetime.now(UTC) + timedelta(days=args.days)).isoformat()
    entries.append(
        {
            "label": args.label,
            "digest": hashlib.sha256(credential.encode("utf-8")).hexdigest(),
            "not_after": expiry,
        }
    )
    written = httpx.post(
        f"{addr}/v1/{args.mount}/data/{args.path}",
        headers=headers,
        json={"data": {"entries": entries}},
        timeout=10,
    )
    if written.status_code >= 400:
        raise SystemExit(f"Vault answered {written.status_code} while writing the operator entries")
    print(f"operator label: {args.label}")
    print(f"expires: {expiry}")
    print(f"credential: {credential}")
    print("This credential is shown once. Store it now.")


if __name__ == "__main__":
    main()
