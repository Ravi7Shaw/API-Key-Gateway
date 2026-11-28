"""Load the development Vault stub with the pepper versions and the operator entry, through its API.

Run as: python -m quotes_api.vault_seed. Used by docker-compose. The demo script does the same in one process.
Environment: VAULT_ADDR, VAULT_ROLE_ID, VAULT_SECRET_ID, SEED_PEPPER_1, SEED_PEPPER_2, SEED_OPERATOR_DIGEST.
"""

from __future__ import annotations

import os
import sys
import time

import httpx


def main() -> int:
    vault = os.environ["VAULT_ADDR"].rstrip("/")
    role, secret = os.environ["VAULT_ROLE_ID"], os.environ["VAULT_SECRET_ID"]
    for _ in range(60):
        try:
            login = httpx.post(f"{vault}/v1/auth/approle/login", json={"role_id": role, "secret_id": secret})
            if login.status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(1)
    else:
        print("the Vault stub did not answer", file=sys.stderr)
        return 1
    headers = {"X-Vault-Token": login.json()["auth"]["client_token"]}
    peppers = {"1": os.environ["SEED_PEPPER_1"], "2": os.environ["SEED_PEPPER_2"]}
    entry = {"label": "seed-operator", "digest": os.environ["SEED_OPERATOR_DIGEST"], "not_after": ""}
    httpx.post(
        f"{vault}/v1/kv/data/quotes-api/pepper", headers=headers, json={"data": peppers}
    ).raise_for_status()
    httpx.post(
        f"{vault}/v1/kv/data/quotes-api/operators", headers=headers, json={"data": {"entries": [entry]}}
    ).raise_for_status()
    print("vault stub seeded")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
