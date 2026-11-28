"""A small HTTP server that answers the Vault endpoints the service uses. For development and tests only.

It is not a substitute for HashiCorp Vault. It exists so the service and its tests can run where a Vault
server cannot be installed. Production must point QUOTES_VAULT_ADDR at a real Vault cluster.
"""

from __future__ import annotations

import argparse
import json
import secrets
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


@dataclass
class StubVault:
    role_id: str = "quotes-api"
    secret_id: str = "stub-secret-id"
    token_ttl: int = 3600
    db_ttl: int = 3600
    db_username: str = "quotes"
    db_password: str = "quotes"
    kv: dict[str, dict[str, Any]] = field(default_factory=dict)
    tokens: set[str] = field(default_factory=set)
    leases: set[str] = field(default_factory=set)
    revoked: list[str] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def login(self, role_id: str, secret_id: str) -> dict[str, Any] | None:
        if role_id != self.role_id or secret_id != self.secret_id:
            return None
        token = "stub." + secrets.token_urlsafe(24)
        with self.lock:
            self.tokens.add(token)
        return {"auth": {"client_token": token, "lease_duration": self.token_ttl, "renewable": True}}

    def issue_db(self) -> dict[str, Any]:
        lease = "database/creds/stub/" + secrets.token_urlsafe(12)
        with self.lock:
            self.leases.add(lease)
        return {
            "lease_id": lease,
            "lease_duration": self.db_ttl,
            "renewable": True,
            "data": {"username": self.db_username, "password": self.db_password},
        }


def _send(handler: BaseHTTPRequestHandler, status: int, body: dict[str, Any] | None = None) -> None:
    payload = json.dumps(body or {}).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(payload)))
    handler.end_headers()
    handler.wfile.write(payload)


def _read_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or 0)
    if length == 0:
        return {}
    parsed: Any = json.loads(handler.rfile.read(length).decode("utf-8"))
    return parsed if isinstance(parsed, dict) else {}


def _authorised(handler: BaseHTTPRequestHandler, vault: StubVault) -> bool:
    token = handler.headers.get("X-Vault-Token", "")
    with vault.lock:
        return token in vault.tokens


def make_handler(vault: StubVault) -> type[BaseHTTPRequestHandler]:
    def log_message(self: BaseHTTPRequestHandler, format: str, *args: Any) -> None:
        return

    def post(self: BaseHTTPRequestHandler) -> None:
        body = _read_body(self)
        if self.path == "/v1/auth/approle/login":
            answer = vault.login(str(body.get("role_id", "")), str(body.get("secret_id", "")))
            if answer is None:
                _send(self, 400, {"errors": ["invalid role"]})
            else:
                _send(self, 200, answer)
            return
        if not _authorised(self, vault):
            _send(self, 403, {"errors": ["permission denied"]})
            return
        if self.path == "/v1/auth/token/renew-self":
            _send(
                self,
                200,
                {"auth": {"client_token": "", "lease_duration": vault.token_ttl, "renewable": True}},
            )
            return
        if self.path.startswith("/v1/kv/data/"):
            key = self.path[len("/v1/kv/data/") :]
            data = body.get("data")
            with vault.lock:
                vault.kv[key] = dict(data) if isinstance(data, dict) else {}
            _send(self, 200, {"data": {"version": 1}})
            return
        _send(self, 404, {"errors": ["unsupported"]})

    def put(self: BaseHTTPRequestHandler) -> None:
        body = _read_body(self)
        if not _authorised(self, vault):
            _send(self, 403, {"errors": ["permission denied"]})
            return
        if self.path == "/v1/sys/leases/revoke":
            lease = str(body.get("lease_id", ""))
            with vault.lock:
                vault.leases.discard(lease)
                vault.revoked.append(lease)
            _send(self, 204)
            return
        _send(self, 404, {"errors": ["unsupported"]})

    def get(self: BaseHTTPRequestHandler) -> None:
        if not _authorised(self, vault):
            _send(self, 403, {"errors": ["permission denied"]})
            return
        if self.path.startswith("/v1/kv/data/"):
            key = self.path[len("/v1/kv/data/") :]
            with vault.lock:
                stored = vault.kv.get(key)
            if stored is None:
                _send(self, 404, {"errors": []})
            else:
                _send(self, 200, {"data": {"data": stored, "metadata": {"version": 1}}})
            return
        if self.path.startswith("/v1/database/creds/"):
            _send(self, 200, vault.issue_db())
            return
        _send(self, 404, {"errors": ["unsupported"]})

    return type(
        "StubVaultHandler",
        (BaseHTTPRequestHandler,),
        {
            "server_version": "stub-vault",
            "log_message": log_message,
            "do_POST": post,
            "do_PUT": put,
            "do_GET": get,
        },
    )


def serve(vault: StubVault, host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), make_handler(vault))
    return server


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Development stub of the Vault endpoints used by the service."
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8200)
    parser.add_argument("--role-id", default="quotes-api")
    parser.add_argument("--secret-id", default="stub-secret-id")
    parser.add_argument("--db-user", default="quotes")
    parser.add_argument("--db-password", default="quotes")
    args = parser.parse_args()
    vault = StubVault(
        role_id=args.role_id, secret_id=args.secret_id, db_username=args.db_user, db_password=args.db_password
    )
    server = serve(vault, args.host, args.port)
    print(f"stub Vault listening on http://{args.host}:{args.port} (development only)", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
