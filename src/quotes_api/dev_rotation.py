"""Development only: replace keys every few seconds, to watch rotation work end to end.

Enabled by QUOTES_DEV_ROTATION_SECONDS (5 to 300). It is refused unless QUOTES_ENV is development,
and the deploy scripts never set it.

On each tick, every active key whose label starts with "rotate-" is asked to be replaced, with an overlap
of one tick. The holder's client renews it on its next check, which the dev watch command does. Replaced keys
that expire without a renewal are revoked, so a company never reaches its live-key limit.
"""

from __future__ import annotations

from redis.asyncio import Redis
from sqlalchemy import select

from quotes_api.db import SessionProvider
from quotes_api.models import ApiKey
from quotes_api.service import request_replacement, revoke_key, utcnow

LABEL_PREFIX = "rotate-"
MIN_SECONDS = 5
MAX_SECONDS = 300


async def dev_rotation_tick(sessions: SessionProvider, redis: Redis, interval: int) -> tuple[int, int]:
    """One step. Returns (keys asked to replace, expired keys revoked)."""
    now = utcnow()
    async with sessions() as session:
        active = (
            (
                await session.execute(
                    select(ApiKey.key_id).where(
                        ApiKey.label.like(f"{LABEL_PREFIX}%"), ApiKey.state == "active"
                    )
                )
            )
            .scalars()
            .all()
        )
        expired = (
            (
                await session.execute(
                    select(ApiKey.key_id).where(
                        ApiKey.label.like(f"{LABEL_PREFIX}%"),
                        ApiKey.state == "retiring",
                        ApiKey.retire_at.is_not(None),
                        ApiKey.retire_at <= now,
                    )
                )
            )
            .scalars()
            .all()
        )
    for key_id in active:
        async with sessions() as session:
            await request_replacement(
                session, redis, key_id=key_id, overlap_seconds=interval, actor="dev-rotation", request_id=None
            )
    for key_id in expired:
        async with sessions() as session:
            await revoke_key(
                session, redis, key_id=key_id, scope="key", actor="dev-rotation", request_id=None
            )
    return len(active), len(expired)
