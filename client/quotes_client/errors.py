"""Errors raised by the client. Every service error carries the code the service returned."""

from __future__ import annotations

from typing import Any


class QuotesError(Exception):
    """A refusal or failure reported by the service, or a local validation error."""

    def __init__(self, status: int, code: str, message: str, body: dict[str, Any] | None = None) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.body = body or {}


class RateLimitError(QuotesError):
    """The service refused the call for its rate. Retry after `retry_after` seconds."""

    def __init__(
        self, status: int, code: str, message: str, retry_after: int, body: dict[str, Any] | None = None
    ) -> None:
        super().__init__(status, code, message, body)
        self.retry_after = retry_after
