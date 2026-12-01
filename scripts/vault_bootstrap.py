#!/usr/bin/env python3
"""Configure a HashiCorp Vault server for the quotes API, and write the service's AppRole login.

Run it against a running Vault, with the root token in the environment. The token is never written to a file.

    export VAULT_ADDR=http://127.0.0.1:8200
    export VAULT_TOKEN=<root token>          # from: docker logs vault 2>&1 | grep "Root Token"
    python3 scripts/vault_bootstrap.py

It does the following, and it is safe to run again:
  1. mounts a KV version 2 store at kv/ (the pepper versions and the operator entries live there);
  2. enables AppRole, and creates the policy and role the service logs in with;
  3. enables the database secrets engine for PostgreSQL, with two roles: quotes-api (serving) and
     quotes-api-migrator (migrations). Each issues a short-lived database user, as design D-31 requires;
  4. creates pepper versions and one operator entry, if they are not there yet;
  5. writes the AppRole role id and secret id to demo/out/vault.env (owner-only).

Settings, as environment variables:
  DB_NAME            database the roles belong to (default quotes_demo)
  DB_HOST            host the Vault server uses to reach PostgreSQL (default host.docker.internal, because
                     Vault runs in Docker; use the host's address when Vault runs elsewhere)
  DB_PORT            PostgreSQL port (default 5432)
  DB_ADMIN_USER      PostgreSQL user Vault uses to create database users (default quotes)
  DB_ADMIN_PASSWORD  its password (default quotes, for the development database)
  VAULT_ENV_FILE     where to write the AppRole login (default demo/out/vault.env)
  OPERATOR_TOKEN_FILE where to write a new operator credential (default demo/out/operator_token.txt)

Nothing secret is printed, except a new operator credential, which is shown once.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
ROLE = "quotes-api"
MIGRATOR = "quotes-api-migrator"
KV_MOUNT = "kv"
PEPPER_PATH = "quotes-api/pepper"
OPERATORS_PATH = "quotes-api/operators"
OPERATOR_LABEL = "bootstrap-operator"
POLICY_HCL = """path "kv/data/quotes-api/*" { capabilities = ["read"] }
path "database/creds/quotes-api" { capabilities = ["read"] }
path "database/creds/quotes-api-migrator" { capabilities = ["read"] }
path "auth/token/renew-self" { capabilities = ["update"] }
path "sys/leases/revoke" { capabilities = ["update"] }
"""


def _env(name: str, default: str) -> str:
    return os.environ.get(name, default)


LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class Vault:
    def __init__(self, addr: str, token: str) -> None:
        host = httpx.URL(addr).host
        # A proxy set in the shell must not carry requests to the local Vault.
        self.http = httpx.Client(
            base_url=addr.rstrip("/"),
            headers={"X-Vault-Token": token},
            timeout=30,
            trust_env=host not in LOOPBACK,
        )

    def call(
        self, method: str, path: str, body: dict[str, Any] | None = None, ok: tuple[int, ...] = (200, 204)
    ) -> dict[str, Any]:
        response = self.http.request(method, path, json=body)
        if response.status_code not in ok:
            errors = response.json().get("errors", []) if response.content else []
            sys.exit(f"Vault refused {method} {path}: HTTP {response.status_code} {errors}")
        return dict(response.json()) if response.content else {}

    def get_or_none(self, path: str) -> dict[str, Any] | None:
        response = self.http.get(path)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            sys.exit(f"Vault refused GET {path}: HTTP {response.status_code}")
        return dict(response.json())


def wait_for_vault(vault: Vault) -> None:
    last = "no answer yet"
    for _ in range(60):
        try:
            response = vault.http.get("/v1/sys/health")
            if response.status_code == 200:
                return
            last = f"HTTP {response.status_code}"
        except httpx.HTTPError as problem:
            last = f"{type(problem).__name__}: {problem}"
        time.sleep(1)
    sys.exit(
        f"Vault did not answer as healthy at {vault.http.base_url}. Last result: {last}.\n"
        "Check that the container is running and unsealed: docker logs --tail 20 vault"
    )


def ensure_kv(vault: Vault) -> None:
    mounts = vault.call("GET", "/v1/sys/mounts").get("data", {})
    if f"{KV_MOUNT}/" not in mounts:
        vault.call("POST", f"/v1/sys/mounts/{KV_MOUNT}", {"type": "kv", "options": {"version": "2"}})


def ensure_approle(vault: Vault) -> None:
    methods = vault.call("GET", "/v1/sys/auth").get("data", {})
    if "approle/" not in methods:
        vault.call("POST", "/v1/sys/auth/approle", {"type": "approle"})


def ensure_policy_and_role(vault: Vault) -> tuple[str, str]:
    vault.call("PUT", f"/v1/sys/policies/acl/{ROLE}", {"policy": POLICY_HCL})
    vault.call(
        "POST",
        f"/v1/auth/approle/role/{ROLE}",
        {
            "token_policies": ROLE,
            "token_ttl": "1h",
            "token_max_ttl": "24h",
            "secret_id_ttl": "0",
            "secret_id_num_uses": "0",
        },
    )
    role_id = str(vault.call("GET", f"/v1/auth/approle/role/{ROLE}/role-id")["data"]["role_id"])
    secret_id = str(vault.call("POST", f"/v1/auth/approle/role/{ROLE}/secret-id", {})["data"]["secret_id"])
    return role_id, secret_id


def serving_statements(db: str) -> list[str]:
    return [
        "CREATE ROLE \"{{name}}\" WITH LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}';",
        f'GRANT CONNECT ON DATABASE "{db}" TO "{{{{name}}}}";',
        'GRANT USAGE ON SCHEMA public TO "{{name}}";',
        'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{{name}}";',
        'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{{name}}";',
        'REVOKE UPDATE, DELETE ON usage_events FROM "{{name}}";',
    ]


def migrator_statements(db: str) -> list[str]:
    return [
        "CREATE ROLE \"{{name}}\" WITH LOGIN PASSWORD '{{password}}' VALID UNTIL '{{expiration}}';",
        f'GRANT CONNECT ON DATABASE "{db}" TO "{{{{name}}}}";',
        'GRANT ALL ON SCHEMA public TO "{{name}}";',
        'GRANT ALL ON ALL TABLES IN SCHEMA public TO "{{name}}";',
        'GRANT ALL ON ALL SEQUENCES IN SCHEMA public TO "{{name}}";',
    ]


def ensure_database(vault: Vault) -> None:
    db = _env("DB_NAME", "quotes_demo")
    host = _env("DB_HOST", "host.docker.internal")
    port = _env("DB_PORT", "5432")
    admin_user = _env("DB_ADMIN_USER", "quotes")
    admin_password = _env("DB_ADMIN_PASSWORD", "quotes")
    mounts = vault.call("GET", "/v1/sys/mounts").get("data", {})
    if "database/" not in mounts:
        vault.call("POST", "/v1/sys/mounts/database", {"type": "database"})
    url = f"postgresql://{{{{username}}}}:{{{{password}}}}@{host}:{port}/{db}?sslmode=disable"
    vault.call(
        "POST",
        "/v1/database/config/quotes-db",
        {
            "plugin_name": "postgresql-database-plugin",
            "allowed_roles": f"{ROLE},{MIGRATOR}",
            "connection_url": url,
            "username": admin_user,
            "password": admin_password,
        },
    )
    vault.call(
        "POST",
        f"/v1/database/roles/{ROLE}",
        {
            "db_name": "quotes-db",
            "creation_statements": serving_statements(db),
            "default_ttl": "1h",
            "max_ttl": "24h",
        },
    )
    vault.call(
        "POST",
        f"/v1/database/roles/{MIGRATOR}",
        {
            "db_name": "quotes-db",
            "creation_statements": migrator_statements(db),
            "default_ttl": "15m",
            "max_ttl": "1h",
        },
    )


def ensure_pepper(vault: Vault) -> None:
    if vault.get_or_none(f"/v1/{KV_MOUNT}/data/{PEPPER_PATH}") is None:
        vault.call(
            "POST",
            f"/v1/{KV_MOUNT}/data/{PEPPER_PATH}",
            {"data": {"1": secrets.token_urlsafe(32), "2": secrets.token_urlsafe(32)}},
        )


def ensure_operator(vault: Vault) -> str | None:
    """Add a bootstrap operator unless this machine already holds one.

    Returns the new credential, or None when nothing new was created.
    """
    token_file = Path(_env("OPERATOR_TOKEN_FILE", str(ROOT / "demo" / "out" / "operator_token.txt")))
    current = vault.get_or_none(f"/v1/{KV_MOUNT}/data/{OPERATORS_PATH}")
    entries: list[dict[str, Any]] = []
    if current is not None:
        entries = list(current.get("data", {}).get("data", {}).get("entries", []))
    if token_file.exists():
        held = hashlib.sha256(token_file.read_text(encoding="utf-8").strip().encode("utf-8")).hexdigest()
        if any(entry.get("digest") == held for entry in entries):
            return None
    credential = f"qop_{secrets.token_urlsafe(24)}"
    entries.append(
        {
            "label": f"{OPERATOR_LABEL}-{int(time.time())}",
            "digest": hashlib.sha256(credential.encode("utf-8")).hexdigest(),
            "not_after": "",
        }
    )
    vault.call("POST", f"/v1/{KV_MOUNT}/data/{OPERATORS_PATH}", {"data": {"entries": entries}})
    token_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(credential + "\n")
    return credential


def write_login(role_id: str, secret_id: str, addr: str) -> Path:
    env_file = Path(_env("VAULT_ENV_FILE", str(ROOT / "demo" / "out" / "vault.env")))
    env_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    body = (
        f"VAULT_ADDR={addr}\n"
        f"VAULT_ROLE_ID={role_id}\n"
        f"VAULT_SECRET_ID={secret_id}\n"
        f"DB_NAME={_env('DB_NAME', 'quotes_demo')}\n"
    )
    fd = os.open(env_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(body)
    return env_file


def main() -> int:
    addr = _env("VAULT_ADDR", "http://127.0.0.1:8200")
    token = os.environ.get("VAULT_TOKEN", "")
    if not token:
        sys.exit("Set VAULT_TOKEN to the Vault root token (docker logs vault 2>&1 | grep 'Root Token').")
    vault = Vault(addr, token)
    wait_for_vault(vault)
    ensure_kv(vault)
    ensure_approle(vault)
    role_id, secret_id = ensure_policy_and_role(vault)
    ensure_database(vault)
    ensure_pepper(vault)
    new_credential = ensure_operator(vault)
    env_file = write_login(role_id, secret_id, addr)
    print(f"Vault at {addr} is configured for the quotes API.")
    print(f"  AppRole login written to {env_file} (owner-only).")
    print(f"  role id: {role_id}")
    if new_credential is not None:
        print("  new operator credential (shown once, also saved owner-only to the operator token file):")
        print(f"  {new_credential}")
    else:
        print("  operator credential: already held on this machine")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
