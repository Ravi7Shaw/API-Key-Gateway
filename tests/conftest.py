"""Shared fixtures.

Tests run against real Postgres and Redis, a Vault-compatible stub, and several API processes.
"""

from __future__ import annotations

import hashlib
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

import httpx
import psycopg
import pytest
from redis import Redis

from quotes_api.vault_stub import StubVault, serve

ROOT = Path(__file__).resolve().parents[1]
TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://quotes:quotes@localhost:5432/quotes_test"
)
TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/1")


def _free_ports(count: int) -> tuple[int, ...]:
    """Ask the operating system for ports that are free right now, so nothing fixed can clash."""
    probes = [socket.socket(socket.AF_INET, socket.SOCK_STREAM) for _ in range(count)]
    try:
        for probe in probes:
            probe.bind(("127.0.0.1", 0))
        return tuple(int(probe.getsockname()[1]) for probe in probes)
    finally:
        for probe in probes:
            probe.close()


VAULT_PORT = int(os.environ.get("QUOTES_TEST_STUB_VAULT_PORT", str(_free_ports(1)[0])))
VAULT_ADDR = f"http://127.0.0.1:{VAULT_PORT}"
ADMIN_TOKEN = "test-admin-token"
ADMIN_LABEL = "test-admin"
TEST_CLOCK = "x-quotes-test-now-ms"
INSTANCE_PORTS = _free_ports(3)
PEPPER_ONE = "test-pepper-one-0123456789abcdef"
PEPPER_TWO = "test-pepper-two-fedcba9876543210"


def _pg_dsn() -> str:
    return TEST_DB_URL.replace("postgresql+psycopg://", "postgresql://")


def _env() -> dict[str, str]:
    return {
        **os.environ,
        "QUOTES_ENV": "test",
        "DATABASE_URL": TEST_DB_URL,
        "REDIS_URL": TEST_REDIS_URL,
        "QUOTES_DB_HOST": "localhost",
        "QUOTES_DB_PORT": "5432",
        "QUOTES_DB_NAME": "quotes_test",
        "QUOTES_VAULT_ADDR": VAULT_ADDR,
        "VAULT_ROLE_ID": "quotes-api",
        "VAULT_SECRET_ID": "test-secret",
        "QUOTES_USAGE_PUSH_INTERVAL": "0.2",
        "QUOTES_FAKE_ROWS": "0",
        "QUOTES_VAULT_REFRESH_SECONDS": "1",
        "QUOTES_VAULT_PROMOTE_SECONDS": "2",
        "QUOTES_VAULT_RETIREMENT_SECONDS": "2",
        "PYTHONPATH": str(ROOT / "src"),
    }


def _wait_port(port: int, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.1)
    raise RuntimeError(f"port {port} did not open")


@dataclass
class Cluster:
    ports: tuple[int, ...]
    procs: dict[int, subprocess.Popen[bytes]] = field(default_factory=dict)
    logs: dict[int, IO[bytes]] = field(default_factory=dict)

    def url(self, index: int = 0) -> str:
        return f"http://127.0.0.1:{self.ports[index]}"

    def start(self, port: int, env: dict[str, str] | None = None) -> None:
        if port not in self.logs:
            self.logs[port] = Path(f"/tmp/quotes-{port}.log").open("ab")
        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "quotes_api.app:create_app",
                "--factory",
                "--port",
                str(port),
                "--log-level",
                "warning",
                "--timeout-graceful-shutdown",
                "5",
            ],
            env=env or _env(),
            stdout=subprocess.DEVNULL,
            stderr=self.logs[port],
            cwd=str(ROOT),
        )
        self.procs[port] = proc
        _wait_port(port)

    def kill(self, port: int) -> None:
        proc = self.procs.pop(port)
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=10)

    def stop_all(self) -> None:
        for proc in self.procs.values():
            proc.send_signal(signal.SIGTERM)
        for proc in self.procs.values():
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
        for handle in self.logs.values():
            handle.close()


def _reset_database() -> None:
    with psycopg.connect(_pg_dsn(), autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    client = Redis.from_url(TEST_REDIS_URL)
    try:
        client.flushdb()
    finally:
        client.close()


def _start_vault_stub() -> StubVault:
    stub = StubVault(
        role_id="quotes-api",
        secret_id="test-secret",
        token_ttl=3600,
        db_ttl=3600,
        db_username="quotes",
        db_password="quotes",
    )
    stub.kv["quotes-api/pepper"] = {"1": PEPPER_ONE, "2": PEPPER_TWO}
    stub.kv["quotes-api/operators"] = {
        "entries": [
            {
                "label": ADMIN_LABEL,
                "digest": hashlib.sha256(ADMIN_TOKEN.encode()).hexdigest(),
                "not_after": "",
            }
        ]
    }
    server = serve(stub, "127.0.0.1", VAULT_PORT)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return stub


@pytest.fixture(scope="session")
def vault() -> StubVault:
    return _start_vault_stub()


@pytest.fixture(scope="session")
def cluster(vault: StubVault) -> Iterator[Cluster]:
    _reset_database()
    env = _env()
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        check=True,
        env=env,
        cwd=str(ROOT),
        capture_output=True,
    )
    seed = subprocess.run(
        [sys.executable, "-m", "quotes_api.cli", "seed"],
        env=env,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert "loadtest" in seed.stdout, seed.stdout
    cl = Cluster(ports=INSTANCE_PORTS)
    for port in INSTANCE_PORTS:
        cl.start(port)
    yield cl
    cl.stop_all()


@pytest.fixture(scope="session")
def admin(cluster: Cluster) -> httpx.Client:
    return httpx.Client(base_url=cluster.url(0), headers={"X-Admin-Token": ADMIN_TOKEN}, timeout=30)


def new_org(admin: httpx.Client, plan: str, name: str = "Test org") -> str:
    response = admin.post("/admin/orgs", json={"name": name, "plan": plan})
    response.raise_for_status()
    return str(response.json()["id"])


def new_key(admin: httpx.Client, org_id: str, label: str = "test") -> dict[str, Any]:
    response = admin.post("/admin/keys", json={"org_id": org_id, "label": label})
    response.raise_for_status()
    return dict(response.json())


def clock_headers(ms: int | None) -> dict[str, str]:
    return {} if ms is None else {TEST_CLOCK: str(ms)}


def minute_now_ms(offset_minutes: int = 0) -> int:
    """A test epoch near real time, on a minute boundary, far enough from now to stay clear of other tests."""
    base = int(time.time() * 1000) // 60_000 * 60_000
    return base + offset_minutes * 60_000


def query(sql: str, *params: Any) -> list[tuple[Any, ...]]:
    with psycopg.connect(_pg_dsn(), autocommit=True) as conn:
        return list(conn.execute(sql, params).fetchall())


def execute(sql: str, *params: Any) -> None:
    """Run a statement that returns no rows (an insert or an update)."""
    with psycopg.connect(_pg_dsn(), autocommit=True) as conn:
        conn.execute(sql, params)
