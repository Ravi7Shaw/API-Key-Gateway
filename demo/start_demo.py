"""Start the whole service for a demonstration, on one machine.

It starts a Vault-compatible stub, loads its secrets through the same API a real Vault uses, applies the
migrations with the migration role, starts the API on port 8080, and creates a demo customer with one key.
The customer's key is written to demo/out/api_key.txt. The operator credential is written to
demo/out/operator_token.txt.
Both files are readable by their owner only.

Requirements: PostgreSQL and Redis running locally, and an empty database named quotes_demo owned by the
role quotes (see demo/README.md).

Usage:  python demo/start_demo.py          (press Ctrl+C to stop everything)
"""

from __future__ import annotations

import hashlib
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "demo" / "out"
VAULT_PORT = 8200
API_PORT = 8080
PEPPER = secrets.token_urlsafe(32)
PEPPER_NEXT = secrets.token_urlsafe(32)
ROLE_ID = "quotes-api"
SECRET_ID = "demo-" + secrets.token_urlsafe(12)
OPERATOR_TOKEN = "qop_" + secrets.token_urlsafe(32)


def env() -> dict[str, str]:
    return {
        **os.environ,
        "QUOTES_ENV": "development",
        "REDIS_URL": "redis://localhost:6379/3",
        "QUOTES_DB_HOST": "localhost",
        "QUOTES_DB_PORT": "5432",
        "QUOTES_DB_NAME": "quotes_demo",
        "QUOTES_VAULT_ADDR": f"http://127.0.0.1:{VAULT_PORT}",
        "VAULT_ROLE_ID": ROLE_ID,
        "VAULT_SECRET_ID": SECRET_ID,
        "PYTHONPATH": str(ROOT / "src"),
    }


def wait_for(url: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=2).status_code < 500:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise SystemExit(f"{url} did not come up")


def write_private(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text + "\n")
    os.chmod(path, 0o600)


def wait_for_vault(vault: str, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            answer = httpx.post(
                f"{vault}/v1/auth/approle/login", json={"role_id": ROLE_ID, "secret_id": SECRET_ID}
            )
            if answer.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    raise SystemExit("the Vault stub did not come up")


def seed_vault(vault: str) -> None:
    """Write the pepper and operator entries through the Vault API, as an operator would."""
    login = httpx.post(f"{vault}/v1/auth/approle/login", json={"role_id": ROLE_ID, "secret_id": SECRET_ID})
    login.raise_for_status()
    token = login.json()["auth"]["client_token"]
    headers = {"X-Vault-Token": token}
    peppers = {"1": PEPPER, "2": PEPPER_NEXT}
    httpx.post(
        f"{vault}/v1/kv/data/quotes-api/pepper", headers=headers, json={"data": peppers}
    ).raise_for_status()
    entry = {
        "label": "demo-operator",
        "digest": hashlib.sha256(OPERATOR_TOKEN.encode("utf-8")).hexdigest(),
        "not_after": "",
    }
    httpx.post(
        f"{vault}/v1/kv/data/quotes-api/operators", headers=headers, json={"data": {"entries": [entry]}}
    ).raise_for_status()


def main() -> int:
    processes: list[subprocess.Popen[bytes]] = []

    def stop(*_: object) -> None:
        for proc in processes:
            proc.send_signal(signal.SIGTERM)
        for proc in processes:
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    vault_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "quotes_api.vault_stub",
            "--port",
            str(VAULT_PORT),
            "--role-id",
            ROLE_ID,
            "--secret-id",
            SECRET_ID,
            "--db-user",
            "quotes",
            "--db-password",
            "quotes",
        ],
        env=env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(ROOT),
    )
    processes.append(vault_proc)
    vault = f"http://127.0.0.1:{VAULT_PORT}"
    wait_for_vault(vault)
    seed_vault(vault)
    print("Vault stub: secrets loaded.")

    subprocess.run([sys.executable, "-m", "quotes_api.cli", "migrate"], env=env(), cwd=str(ROOT), check=True)
    subprocess.run([sys.executable, "-m", "quotes_api.cli", "seed"], env=env(), cwd=str(ROOT), check=True)
    print("Database: migrated and plans loaded.")

    api = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "quotes_api.app:create_app",
            "--factory",
            "--port",
            str(API_PORT),
            "--log-level",
            "warning",
        ],
        env=env(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        cwd=str(ROOT),
    )
    processes.append(api)
    base = f"http://127.0.0.1:{API_PORT}"
    wait_for(f"{base}/readyz")
    print(f"API: running on {base}")

    admin = {"X-Admin-Token": OPERATOR_TOKEN}
    org = httpx.post(f"{base}/admin/orgs", headers=admin, json={"name": "Demo Customer", "plan": "pro"})
    org.raise_for_status()
    org_id = org.json()["id"]
    issued = httpx.post(f"{base}/admin/keys", headers=admin, json={"org_id": org_id, "label": "demo"})
    issued.raise_for_status()
    api_key = issued.json()["api_key"]

    write_private(OUT / "api_key.txt", api_key)
    write_private(OUT / "operator_token.txt", OPERATOR_TOKEN)
    print()
    print(f"Demo customer created: {org_id} on the pro plan.")
    print(f"Customer key written to {OUT / 'api_key.txt'} (owner-only).")
    print()
    print("Now, in another terminal, run the client set-up with that key:")
    print(f'  cd client && python setup.py --api-key "$(cat ../demo/out/api_key.txt)" --base-url {base}')
    print()
    print("Press Ctrl+C to stop the demo.")
    try:
        while True:
            time.sleep(1)
            if api.poll() is not None:
                print("API stopped unexpectedly.", file=sys.stderr)
                return 1
    finally:
        stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
