"""One error envelope for every failure (design 6.3)."""

from __future__ import annotations

from typing import Any


class ApiError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        headers: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers or {}
        self.body = body or {}

    def envelope(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, **self.body}}


def not_found(what: str) -> ApiError:
    return ApiError(404, "not_found", f"{what} was not found.")


def conflict(code: str, message: str, **body: Any) -> ApiError:
    return ApiError(409, code, message, body=body)


def unavailable(code: str, message: str, retry_after: int = 5) -> ApiError:
    return ApiError(503, code, message, headers={"Retry-After": str(retry_after)})
