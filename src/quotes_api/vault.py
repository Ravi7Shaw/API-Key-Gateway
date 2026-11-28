"""Minimal HashiCorp Vault HTTP client.

AppRole login, token renewal, KV version 2, database credentials and lease revocation.

Only the calls the service makes are implemented. Secrets are returned to the caller and never logged.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, cast

import httpx


class VaultError(RuntimeError):
    """Raised when Vault refuses a request or its answer is not what the service expects."""


@dataclass(frozen=True)
class TokenInfo:
    token: str
    ttl: int
    renewable: bool


@dataclass(frozen=True)
class DbCredential:
    lease_id: str
    ttl: int
    username: str
    password: str


def _object(response: httpx.Response) -> dict[str, Any]:
    if response.status_code >= 400:
        raise VaultError(f"Vault answered {response.status_code}")
    body: object = response.json()
    if not isinstance(body, dict):
        raise VaultError("Vault answered with something other than an object")
    return cast("dict[str, Any]", body)


class VaultClient:
    def __init__(self, addr: str, timeout: float = 5.0) -> None:
        self._http = httpx.AsyncClient(base_url=addr.rstrip("/"), timeout=timeout)
        self._token: str | None = None

    def set_token(self, token: str) -> None:
        self._token = token

    def _headers(self) -> dict[str, str]:
        return {"X-Vault-Token": self._token} if self._token else {}

    async def approle_login(self, role_id: str, secret_id: str) -> TokenInfo:
        body = _object(
            await self._http.post("/v1/auth/approle/login", json={"role_id": role_id, "secret_id": secret_id})
        )
        auth = _auth(body)
        self._token = auth.token
        return auth

    async def renew_self(self) -> int:
        body = _object(await self._http.post("/v1/auth/token/renew-self", headers=self._headers()))
        return _auth(body).ttl

    async def kv_read(self, mount: str, path: str) -> dict[str, Any] | None:
        response = await self._http.get(f"/v1/{mount}/data/{path}", headers=self._headers())
        if response.status_code == 404:
            return None
        outer = _object(response).get("data")
        if not isinstance(outer, dict):
            raise VaultError("KV answer has no data")
        inner = cast("dict[str, Any]", outer).get("data")
        if not isinstance(inner, dict):
            raise VaultError("KV answer has no secret data")
        return cast("dict[str, Any]", inner)

    async def kv_write(self, mount: str, path: str, data: dict[str, Any]) -> None:
        response = await self._http.post(
            f"/v1/{mount}/data/{path}", json={"data": data}, headers=self._headers()
        )
        _object(response)

    async def database_credential(self, role: str) -> DbCredential:
        body = _object(await self._http.get(f"/v1/database/creds/{role}", headers=self._headers()))
        data = body.get("data")
        if not isinstance(data, dict):
            raise VaultError("database answer has no data")
        typed = cast("dict[str, Any]", data)
        return DbCredential(
            lease_id=str(body["lease_id"]),
            ttl=int(body["lease_duration"]),
            username=str(typed["username"]),
            password=str(typed["password"]),
        )

    async def revoke_lease(self, lease_id: str) -> None:
        response = await self._http.put(
            "/v1/sys/leases/revoke", json={"lease_id": lease_id}, headers=self._headers()
        )
        if response.status_code >= 400:
            raise VaultError(f"Vault answered {response.status_code} while revoking a lease")

    async def close(self) -> None:
        await self._http.aclose()


def _auth(body: dict[str, Any]) -> TokenInfo:
    auth = body.get("auth")
    if not isinstance(auth, dict):
        raise VaultError("Vault answer has no auth block")
    typed = cast("dict[str, Any]", auth)
    return TokenInfo(
        token=str(typed.get("client_token", "")),
        ttl=int(typed.get("lease_duration", 0)),
        renewable=bool(typed.get("renewable", False)),
    )
