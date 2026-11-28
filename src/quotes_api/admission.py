"""Typed wrapper around the admission script. Redis replies are converted here, once.

Reply layout after the return code (the ``values`` tuple):

* ADMITTED / VERIFIED: remaining millitokens, used this period, quota, resets_at_ms,
  period (YYYYMM), plan_version_id, price_paise, rate_per_sec, burst, matched_index, notice
  (notice is 1 when an administrator has asked the holder to replace the key)
* RATE_LIMITED:        retry_ms, strikes, new_strike (1 when this rejection recorded a new strike)
* QUOTA:               resets_at_ms, used, quota
* ABUSE_BLOCKED:       retry_ms, blocked_until_ms, created (1 when this request created the block)
* ABUSE_BLOCKED (existing block) also uses retry_ms, blocked_until_ms, 0
"""

from __future__ import annotations

from dataclasses import dataclass
from importlib import resources
from typing import Final, cast

from redis.asyncio import Redis

_SCRIPT_TEXT: Final[str] = resources.files("quotes_api").joinpath("admit.lua").read_text(encoding="utf-8")

CODE_ADMITTED = 0
CODE_INVALID = 1
CODE_REVOKED = 2
CODE_EXPIRED = 3
CODE_RATE_LIMITED = 4
CODE_QUOTA = 5
CODE_BLOCKED = 6
CODE_NEED_KEY = 7
CODE_NEED_ORG = 8
CODE_NEED_SEED = 9


@dataclass(frozen=True)
class Admission:
    code: int
    values: tuple[int, ...]

    def value(self, index: int) -> int:
        return self.values[index] if index < len(self.values) else 0


class AdmissionScript:
    def __init__(self, redis: Redis) -> None:
        self._script = redis.register_script(_SCRIPT_TEXT)

    async def run(
        self,
        *,
        mode: str,
        key_record: str,
        now_override_ms: int | None,
        cost: int,
        digests: list[str],
    ) -> Admission:
        override = "" if now_override_ms is None else str(now_override_ms)
        args: list[str] = [mode, override, str(cost), str(len(digests)), *digests]
        raw = await self._script(keys=[key_record], args=args)
        values = [int(v) for v in cast("list[int]", raw)]
        return Admission(code=values[0], values=tuple(values[1:]))
