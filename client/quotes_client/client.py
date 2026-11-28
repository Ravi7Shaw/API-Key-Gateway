"""HTTP client.

It checks the key format locally, honours Retry-After, and never retries a refusal that
retrying cannot fix. With auto_refresh on, it rotates its own key shortly before the key
expires, and tells on_rotate about the new key so the customer can save it.
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from quotes_client import store
from quotes_client.errors import QuotesError, RateLimitError

KEY_PATTERN = re.compile(r"^qk_[0-9a-hjkmnp-tv-z]{12}\.[A-Za-z0-9_-]{43}$")
RETRYABLE_CODES = frozenset(
    {"rate_limited", "limiter_unavailable", "database_unavailable", "ledger_unavailable"}
)
MAX_WAIT_SECONDS = 60
DEFAULT_REFRESH_MARGIN_SECONDS = 300


def is_well_formed_key(key: str) -> bool:
    return KEY_PATTERN.match(key) is not None


@dataclass(frozen=True)
class Response:
    status: int
    body: dict[str, Any]
    headers: dict[str, str]


class QuotesClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        timeout: float = 10.0,
        max_retries: int = 3,
        auto_refresh: bool = False,
        refresh_margin_seconds: int = DEFAULT_REFRESH_MARGIN_SECONDS,
        on_rotate: Callable[[str], None] | None = None,
    ) -> None:
        if not is_well_formed_key(api_key):
            raise QuotesError(0, "invalid_key", "The key is not in the expected format. Nothing was sent.")
        self._base = base_url.rstrip("/")
        self._key = api_key
        self._timeout = timeout
        self._max_retries = max_retries
        self._auto_refresh = auto_refresh
        self._refresh_margin = refresh_margin_seconds
        self._on_rotate = on_rotate
        self._expires_at: datetime | None = None
        self._expiry_known = False

    @classmethod
    def from_config(cls, config_dir: Path = store.DEFAULT_DIR, **options: Any) -> QuotesClient:
        """A client from the saved settings.

        Automatic rotation is on, and each new key is saved as it arrives.
        """
        saved = store.load(config_dir)
        if saved is None:
            raise QuotesError(0, "no_config", "No saved key. Run setup.py with your key first.")
        base_url = saved["base_url"]

        def keep(new_key: str) -> None:
            store.save(base_url, new_key, config_dir)

        options.setdefault("auto_refresh", True)
        options.setdefault("on_rotate", keep)
        return cls(base_url, saved["api_key"], **options)

    @property
    def api_key(self) -> str:
        """The key this client is currently using."""
        return self._key

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Response:
        url = f"{self._base}{path}"
        if params:
            url += "?" + urllib.parse.urlencode(params)
        headers = {
            "Authorization": f"Bearer {self._key}",
            "Accept": "application/json",
            "User-Agent": "quotes-client/0.3",
            **(extra_headers or {}),
        }
        request = urllib.request.Request(url, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as answer:
                return Response(
                    answer.status, _json_body(answer.read()), _lower_headers(answer.headers.items())
                )
        except urllib.error.HTTPError as failure:
            return Response(failure.code, _json_body(failure.read()), _lower_headers(failure.headers.items()))
        except urllib.error.URLError as failure:
            reason = f"The service could not be reached: {failure.reason}"
            raise QuotesError(0, "unreachable", reason) from failure

    def _checked(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> Response:
        attempt = 0
        while True:
            response = self._send(method, path, params=params, extra_headers=extra_headers)
            if response.status < 400:
                self._react_to_notice(response)
                return response
            error = response.body.get("error", {})
            code = str(error.get("code", "http_error"))
            message = str(error.get("message", f"HTTP {response.status}"))
            retry_after = _retry_after(response)
            if code in RETRYABLE_CODES and attempt < self._max_retries and retry_after is not None:
                attempt += 1
                time.sleep(min(retry_after, MAX_WAIT_SECONDS))
                continue
            if code == "rate_limited" and retry_after is not None:
                raise RateLimitError(response.status, code, message, retry_after, error)
            raise QuotesError(response.status, code, message, error)

    def key_status(self) -> dict[str, Any]:
        """Check that the key is accepted. Free: nothing is charged."""
        body = self._checked("GET", "/v1/key/status").body
        self._remember_expiry(body.get("expires_at"))
        return body

    def rotate_key(self) -> dict[str, Any]:
        """Replace this key with a successor. The old key keeps working through its overlap.

        The new key is used from now on, and on_rotate (if given) is told about it so it can be saved.
        """
        body = self._checked("POST", "/v1/keys/rotate").body
        self._key = str(body["api_key"])
        self._remember_expiry(body.get("expires_at"))
        if self._on_rotate is not None:
            self._on_rotate(self._key)
        return body

    def quote(self, symbol: str | None = None, *, idempotency_key: str | None = None) -> dict[str, Any]:
        """One billable quote. Pass the same idempotency_key to retry safely after a lost response."""
        self._refresh_if_due()
        params = {"symbol": symbol} if symbol else None
        headers = {"Idempotency-Key": idempotency_key} if idempotency_key else None
        response = self._checked("GET", "/v1/quote", params=params, extra_headers=headers)
        return {**response.body, "_replayed": response.headers.get("idempotent-replay") == "true"}

    def usage(self, *, granularity: str = "day") -> dict[str, Any]:
        """Usage this month, what is left, and the amount in paise. Free: nothing is charged."""
        self._refresh_if_due()
        return self._checked("GET", "/usage", params={"granularity": granularity}).body

    def _remember_expiry(self, stamp: object) -> None:
        self._expiry_known = True
        if isinstance(stamp, str) and stamp:
            self._expires_at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        else:
            self._expires_at = None

    def _react_to_notice(self, response: Response) -> None:
        """An administrator asked this key to be replaced. With auto_refresh on, create the replacement now,
        while this key still works. The replacement is handed to on_rotate, which saves it."""
        if not self._auto_refresh or response.headers.get("x-key-notice") != "replace-requested":
            return
        try:
            self.rotate_key()
        except QuotesError as refusal:
            if refusal.code not in ("rotation_rate_limited", "key_not_active"):
                raise

    def _refresh_if_due(self) -> None:
        """With auto_refresh on, rotate the key before it expires.

        A refusal to rotate because of the rate limit keeps the current key.
        """
        if not self._auto_refresh:
            return
        if not self._expiry_known:
            self.key_status()
        if self._expires_at is None:
            return
        remaining = (self._expires_at - datetime.now(UTC)).total_seconds()
        if remaining > self._refresh_margin:
            return
        try:
            self.rotate_key()
        except QuotesError as refusal:
            if refusal.code != "rotation_rate_limited":
                raise

    @staticmethod
    def new_idempotency_key() -> str:
        return uuid.uuid4().hex


def _json_body(raw: bytes) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return {"error": {"code": "unexpected_response", "message": "The response was not JSON."}}
    return parsed if isinstance(parsed, dict) else {}


def _lower_headers(items: Iterable[tuple[str, str]]) -> dict[str, str]:
    """HTTP header names are case-insensitive. Keep them in one case so lookups never miss."""
    return {name.lower(): value for name, value in items}


def _retry_after(response: Response) -> int | None:
    header = response.headers.get("retry-after")
    if header is not None and header.isdigit():
        return int(header)
    error = response.body.get("error", {})
    value = error.get("retry_after_seconds")
    return int(value) if isinstance(value, int) else None
