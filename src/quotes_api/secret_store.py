"""Secrets held in Vault.

These are the pepper versions, the operator credentials and the serving database credential.

Rules (design section 5.5):
* A version present when the service starts is in service at once. A version that appears later is used only
  for verification until it has been seen for the promotion window. Then it signs new keys.
* A version removed from Vault is kept for verification until no key record refers to it.
* Operator entries expire at their own time. Each is checked in constant time.
* The serving database credential is renewed at two thirds of its lifetime.
  The old one is revoked after the swap.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import httpx

from quotes_api.config import VaultSettings
from quotes_api.keys import digest
from quotes_api.vault import DbCredential, VaultClient, VaultError

log = logging.getLogger("quotes_api.secrets")
RENEW_AT_FRACTION = 2 / 3

DatabaseHook = Callable[[DbCredential], Awaitable[None]]
RetirementGuard = Callable[[int], Awaitable[bool]]


@dataclass(frozen=True)
class SigningPepper:
    version: int
    secret: str


@dataclass(frozen=True)
class OperatorEntry:
    label: str
    digest: str
    not_after: datetime | None


def _operator_entries(raw: object) -> list[OperatorEntry]:
    if not isinstance(raw, list):
        raise VaultError("operator entries are not a list")
    entries: list[OperatorEntry] = []
    for item in raw:
        if not isinstance(item, dict):
            raise VaultError("operator entry is not an object")
        typed = cast("dict[str, Any]", item)
        not_after_raw = str(typed.get("not_after", ""))
        not_after = datetime.fromisoformat(not_after_raw) if not_after_raw else None
        if not_after is not None and not_after.tzinfo is None:
            not_after = not_after.replace(tzinfo=UTC)
        entries.append(
            OperatorEntry(label=str(typed["label"]), digest=str(typed["digest"]), not_after=not_after)
        )
    return entries


class SecretManager:
    def __init__(
        self,
        settings: VaultSettings,
        environment: str,
        on_database: DatabaseHook,
        retirement_guard: RetirementGuard,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._cfg = settings
        self._environment = environment
        self._on_database = on_database
        self._retirement_guard = retirement_guard
        self._clock = clock
        self._client = VaultClient(settings.addr)
        self._peppers: dict[int, str] = {}
        self._first_seen: dict[int, float] = {}
        self._retiring: set[int] = set()
        self._signing: int | None = None
        self._operators: list[OperatorEntry] = []
        self._database: DbCredential | None = None
        self._database_issued: float = 0.0
        self._token_ttl = 0
        self._tasks: list[asyncio.Task[None]] = []
        self.ready = False
        self.ready_event = asyncio.Event()
        self.last_error: str | None = None

    # ------------------------------------------------------------ start-up

    async def start(self) -> None:
        """Authenticate, load every secret, and install the serving database credential."""
        info = await self._client.approle_login(self._cfg.role_id, self._cfg.secret_id)
        if self._environment == "production" and info.ttl <= 0:
            raise VaultError("a Vault token without a lifetime is refused in production")
        self._token_ttl = info.ttl
        await self._load(initial=True)
        credential = await self._client.database_credential(self._cfg.db_role)
        await self._install_database(credential)
        self.ready = True
        self.ready_event.set()

    async def run(self) -> None:
        """Start with backoff until it succeeds, then keep the secrets current until cancelled."""
        delay = 1.0
        while not self.ready:
            try:
                await self.start()
                self.last_error = None
            except (VaultError, httpx.HTTPError) as exc:
                self.last_error = type(exc).__name__
                log.warning("secrets not loaded yet: %s", self.last_error)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 30.0)
        self._tasks = [
            asyncio.create_task(self._refresh_loop()),
            asyncio.create_task(self._token_loop()),
            asyncio.create_task(self._database_loop()),
            asyncio.create_task(self._retirement_loop()),
        ]
        await asyncio.gather(*self._tasks)

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._database is not None:
            try:
                await self._client.revoke_lease(self._database.lease_id)
            except (VaultError, httpx.HTTPError):
                log.warning("the database lease could not be revoked at shutdown")
        await self._client.close()

    # ------------------------------------------------------------ loading

    async def _load(self, *, initial: bool = False) -> None:
        raw = await self._client.kv_read(self._cfg.kv_mount, self._cfg.pepper_path)
        if raw is None:
            raise VaultError("the pepper path is empty")
        now = self._clock()
        incoming = {int(version): str(secret) for version, secret in raw.items()}
        for version in incoming:
            if version not in self._first_seen:
                self._first_seen[version] = now - self._cfg.promote_seconds if initial else now
        for version in list(self._peppers):
            if version not in incoming and version not in self._retiring:
                self._retiring.add(version)
        for version in incoming:
            self._retiring.discard(version)
        self._peppers.update(incoming)

        promoted = [
            version for version in incoming if now - self._first_seen[version] >= self._cfg.promote_seconds
        ]
        if promoted:
            self._signing = max(promoted)
        if self._signing is None:
            raise VaultError("no pepper version has been promoted yet")

        operators_raw = await self._client.kv_read(self._cfg.kv_mount, self._cfg.operators_path)
        if operators_raw is None:
            raise VaultError("the operator path is empty")
        self._operators = _operator_entries(operators_raw.get("entries", []))

    async def _install_database(self, credential: DbCredential) -> None:
        previous = self._database
        await self._on_database(credential)
        self._database = credential
        self._database_issued = self._clock()
        if previous is not None:
            try:
                await self._client.revoke_lease(previous.lease_id)
            except (VaultError, httpx.HTTPError):
                log.warning("a previous database lease could not be revoked")

    # ------------------------------------------------------------ loops

    async def _refresh_loop(self) -> None:
        while True:
            await asyncio.sleep(self._cfg.refresh_seconds)
            try:
                await self._load()
            except (VaultError, httpx.HTTPError) as exc:
                log.warning("secret refresh failed: %s", type(exc).__name__)

    async def _token_loop(self) -> None:
        while True:
            await asyncio.sleep(max(1.0, self._token_ttl / 2) if self._token_ttl else 60.0)
            try:
                self._token_ttl = await self._client.renew_self()
            except (VaultError, httpx.HTTPError):
                try:
                    info = await self._client.approle_login(self._cfg.role_id, self._cfg.secret_id)
                    self._token_ttl = info.ttl
                except (VaultError, httpx.HTTPError) as exc:
                    log.warning("token renewal failed: %s", type(exc).__name__)

    async def _database_loop(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            current = self._database
            if current is None:
                continue
            if self._clock() - self._database_issued < current.ttl * RENEW_AT_FRACTION:
                continue
            try:
                await self._install_database(await self._client.database_credential(self._cfg.db_role))
            except (VaultError, httpx.HTTPError) as exc:
                log.warning("database credential renewal failed: %s", type(exc).__name__)

    async def _retirement_loop(self) -> None:
        while True:
            await asyncio.sleep(self._cfg.retirement_seconds)
            for version in sorted(self._retiring):
                try:
                    if await self._retirement_guard(version):
                        self._retiring.discard(version)
                        self._peppers.pop(version, None)
                        self._first_seen.pop(version, None)
                        log.info("pepper version %d retired: no key refers to it", version)
                except Exception:
                    log.warning("retirement check failed for pepper version %d", version)

    # ------------------------------------------------------------ accessors

    def signing_pepper(self) -> SigningPepper:
        if self._signing is None:
            raise VaultError("no pepper version is available")
        return SigningPepper(version=self._signing, secret=self._peppers[self._signing])

    def digests_for(self, secret: str) -> list[tuple[int, str]]:
        """Digests of a presented secret under every version the service accepts, lowest version first."""
        return [
            (version, digest(self._peppers[version].encode("utf-8"), secret))
            for version in sorted(self._peppers)
        ]

    def pepper_versions(self) -> list[int]:
        return sorted(self._peppers)

    def operator_label(self, token: str) -> str | None:
        """Label of the live operator entry that matches the token, or None. Every entry is compared."""
        presented = hashlib.sha256(token.encode("utf-8")).hexdigest()
        now = datetime.now(UTC)
        found: str | None = None
        for entry in self._operators:
            if entry.not_after is not None and now >= entry.not_after:
                continue
            if hmac.compare_digest(presented.encode("ascii"), entry.digest.encode("ascii")):
                found = entry.label
        return found
