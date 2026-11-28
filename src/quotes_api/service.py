"""Business operations: organisations, plans, keys, revocation, abuse unblocking, ledger, usage.

Ordering rules (design sections 7 and 9.4):
* Plan and key records reach Redis after their Postgres commit.
  A failed Redis write heals on the next miss.
* Revocation writes the Redis tombstone first, then commits to Postgres, and never clears a tombstone.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from redis.asyncio import Redis
from sqlalchemy import func, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession

from quotes_api import redis_keys
from quotes_api.db import SessionProvider
from quotes_api.errors import ApiError, conflict, not_found, unavailable
from quotes_api.keys import NewKey, digest, generate_key
from quotes_api.models import (
    AbuseEvent,
    ApiKey,
    AuditEvent,
    Organization,
    OrgPlanHistory,
    Plan,
    PlanVersion,
    UsageEvent,
)
from quotes_api.plans import PLANS, TEST_PLANS, PlanSpec
from quotes_api.secret_store import SigningPepper

MAX_LIVE_KEYS_PER_ORG = 10
NEGATIVE_CACHE_SECONDS = 30
COUNTER_TTL_SECONDS = 40 * 86400


def utcnow() -> datetime:
    return datetime.now(UTC)


def period_of(moment: datetime) -> int:
    return moment.year * 100 + moment.month


def period_bounds(period: int) -> tuple[datetime, datetime]:
    year, month = divmod(period, 100)
    start = datetime(year, month, 1, tzinfo=UTC)
    end = datetime(year + (month == 12), month % 12 + 1, 1, tzinfo=UTC)
    return start, end


def new_org_id() -> str:
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    return "org_" + "".join(secrets.choice(alphabet) for _ in range(12))


@dataclass(frozen=True)
class IssuedKey:
    row: ApiKey
    secret: NewKey


async def seed_plans(session: AsyncSession, environment: str) -> list[str]:
    """Insert the plan catalogue. Idempotent. Test plans are refused outside test and development."""
    specs: list[PlanSpec] = list(PLANS)
    if environment != "production":
        specs.extend(TEST_PLANS if environment == "test" else [])
    created: list[str] = []
    for spec in specs:
        if await session.get(Plan, spec.name) is not None:
            continue
        session.add(Plan(name=spec.name))
        session.add(
            PlanVersion(
                plan_name=spec.name,
                version=1,
                rate_per_sec=spec.rate_per_sec,
                burst=spec.burst,
                monthly_quota=spec.monthly_quota,
                price_per_call_paise=spec.price_per_call_paise,
            )
        )
        created.append(spec.name)
    await session.commit()
    return created


async def latest_plan_version(session: AsyncSession, plan_name: str) -> PlanVersion:
    result = await session.execute(
        select(PlanVersion)
        .where(PlanVersion.plan_name == plan_name)
        .order_by(PlanVersion.version.desc())
        .limit(1)
    )
    version = result.scalar_one_or_none()
    if version is None:
        raise ApiError(422, "unknown_plan", f"The plan '{plan_name}' does not exist.")
    return version


async def write_org_plan(redis: Redis, org_id: str, version: PlanVersion) -> None:
    await redis.hset(
        redis_keys.org_plan(org_id),
        mapping={
            "rate": version.rate_per_sec,
            "burst": version.burst,
            "quota": version.monthly_quota,
            "price_paise": version.price_per_call_paise,
            "plan_version_id": version.id,
            "plan_name": version.plan_name,
        },
    )


async def write_key_record(
    redis: Redis,
    *,
    key_id: str,
    org_id: str,
    lineage_id: str,
    state: str,
    key_digest: str,
    pepper_version: int,
    retire_at: datetime | None,
    expires_at: datetime | None,
    notice: int = 0,
) -> None:
    await redis.hset(
        redis_keys.key_record(key_id),
        mapping={
            "org": org_id,
            "lineage": lineage_id,
            "state": state,
            "digest": key_digest,
            "pepper_version": pepper_version,
            "retire_at_ms": _ms(retire_at),
            "expires_at_ms": _ms(expires_at),
            "notice": notice,
        },
    )
    await redis.delete(redis_keys.negative(key_id))


def _notice(row: ApiKey) -> int:
    return 1 if row.replacement_requested_at is not None else 0


def _ms(moment: datetime | None) -> int:
    return 0 if moment is None else int(moment.timestamp() * 1000)


async def audit(
    session: AsyncSession, actor: str, action: str, target: str, request_id: str | None, **details: Any
) -> None:
    session.add(AuditEvent(actor=actor, action=action, target=target, request_id=request_id, details=details))


async def create_org(
    session: AsyncSession, redis: Redis, *, name: str, plan_name: str, actor: str, request_id: str | None
) -> Organization:
    version = await latest_plan_version(session, plan_name)
    org = Organization(id=new_org_id(), name=name, plan_name=plan_name, plan_version_id=version.id)
    session.add(org)
    await session.flush()  # parent row first: the models declare no relationships, so ordering is explicit
    session.add(
        OrgPlanHistory(
            org_id=org.id,
            plan_version_id=version.id,
            effective_from=utcnow(),
            changed_by=actor,
            reason="organisation created",
        )
    )
    await audit(session, actor, "org.create", org.id, request_id, plan=plan_name)
    await session.commit()
    await write_org_plan(redis, org.id, version)
    return org


async def get_org(session: AsyncSession, org_id: str) -> Organization:
    org = await session.get(Organization, org_id)
    if org is None:
        raise not_found("The organisation")
    return org


async def create_key(
    session: AsyncSession,
    redis: Redis,
    signing: SigningPepper,
    *,
    org_id: str,
    label: str,
    actor: str,
    request_id: str | None,
    ttl_seconds: int | None = None,
) -> IssuedKey:
    await get_org(session, org_id)
    live = await session.scalar(
        select(func.count()).select_from(ApiKey).where(ApiKey.org_id == org_id, ApiKey.state != "revoked")
    )
    if live is not None and live >= MAX_LIVE_KEYS_PER_ORG:
        raise conflict(
            "too_many_live_keys", f"This organisation already has {MAX_LIVE_KEYS_PER_ORG} live keys."
        )
    issued = _new_row(
        signing, org_id=org_id, label=label, lineage_id=None, parent=None, ttl_seconds=ttl_seconds
    )
    session.add(issued.row)
    await audit(
        session, actor, "key.create", issued.row.key_id, request_id, org_id=org_id, managed=issued.row.managed
    )
    await session.commit()
    await _write_row(redis, issued.row)
    return issued


def _new_row(
    signing: SigningPepper,
    *,
    org_id: str,
    label: str,
    lineage_id: str | None,
    parent: ApiKey | None,
    ttl_seconds: int | None,
) -> IssuedKey:
    secret = generate_key()
    created = utcnow()
    expires = created + timedelta(seconds=ttl_seconds) if ttl_seconds else None
    row = ApiKey(
        key_id=secret.key_id,
        org_id=org_id,
        lineage_id=lineage_id or secret.key_id,
        parent_key_id=parent.key_id if parent else None,
        state="active",
        label=label[:120],
        digest=digest(signing.secret.encode("utf-8"), secret.secret),
        pepper_version=signing.version,
        last4=secret.last4,
        managed=expires is not None,
        created_at=created,
        expires_at=expires,
    )
    return IssuedKey(row=row, secret=secret)


def build_key_row(signing: SigningPepper, *, org_id: str, label: str, ttl_seconds: int | None) -> IssuedKey:
    """A new key row for an organisation, with its digest under the signing pepper. Not yet stored."""
    return _new_row(
        signing, org_id=org_id, label=label, lineage_id=None, parent=None, ttl_seconds=ttl_seconds
    )


async def request_replacement(
    session: AsyncSession,
    redis: Redis,
    *,
    key_id: str,
    overlap_seconds: int,
    actor: str,
    request_id: str | None,
) -> ApiKey:
    """Ask the holder to replace a key. The key keeps working for the overlap, and the holder's client
    creates the successor itself, because only the holder has the secret."""
    key = await session.get(ApiKey, key_id)
    if key is None:
        raise not_found("The key")
    if key.state == "revoked":
        raise conflict("key_revoked", "A revoked key cannot be replaced.")
    now = utcnow()
    key.state = "retiring"
    key.replacement_requested_at = now
    key.retire_at = now + timedelta(seconds=overlap_seconds)
    await audit(session, actor, "key.replace_requested", key_id, request_id, overlap_seconds=overlap_seconds)
    await session.commit()
    await _write_row(redis, key)
    return key


async def _write_row(redis: Redis, row: ApiKey) -> None:
    await write_key_record(
        redis,
        key_id=row.key_id,
        org_id=row.org_id,
        lineage_id=row.lineage_id,
        state=row.state,
        key_digest=row.digest,
        pepper_version=row.pepper_version,
        retire_at=row.retire_at,
        expires_at=row.expires_at,
        notice=_notice(row),
    )


async def load_key_into_redis(session: AsyncSession, redis: Redis, key_id: str) -> ApiKey | None:
    """Cache-miss path: read one key from Postgres, once, and remember misses for 30 seconds (design 7.2)."""
    if await redis.exists(redis_keys.negative(key_id)):
        return None
    row = await session.get(ApiKey, key_id)
    if row is None:
        await redis.set(redis_keys.negative(key_id), "1", ex=NEGATIVE_CACHE_SECONDS)
        return None
    await write_key_record(
        redis,
        key_id=row.key_id,
        org_id=row.org_id,
        lineage_id=row.lineage_id,
        state=row.state,
        key_digest=row.digest,
        pepper_version=row.pepper_version,
        retire_at=row.retire_at,
        expires_at=row.expires_at,
        notice=_notice(row),
    )
    return row


async def load_org_into_redis(session: AsyncSession, redis: Redis, org_id: str) -> bool:
    org = await session.get(Organization, org_id)
    if org is None:
        return False
    version = await session.get(PlanVersion, org.plan_version_id)
    if version is None:
        return False
    await write_org_plan(redis, org.id, version)
    return True


async def rotate_key(
    session: AsyncSession,
    redis: Redis,
    signing: SigningPepper,
    *,
    key_id: str,
    actor: str,
    request_id: str | None,
    overlap_seconds: int,
) -> IssuedKey:
    old = await session.get(ApiKey, key_id)
    if old is None:
        raise not_found("The key")
    if old.state == "revoked":
        raise conflict("key_revoked", "A revoked key cannot be rotated.")
    live = await session.scalar(
        select(func.count()).select_from(ApiKey).where(ApiKey.org_id == old.org_id, ApiKey.state != "revoked")
    )
    if live is not None and live >= MAX_LIVE_KEYS_PER_ORG:
        raise conflict(
            "too_many_live_keys", f"This organisation already has {MAX_LIVE_KEYS_PER_ORG} live keys."
        )
    ttl = None
    if old.managed and old.expires_at is not None:
        ttl = int((old.expires_at - old.created_at).total_seconds())
    issued = _new_row(
        signing, org_id=old.org_id, label=old.label, lineage_id=old.lineage_id, parent=old, ttl_seconds=ttl
    )
    if old.state != "retiring":
        old.state = "retiring"
        old.retire_at = utcnow() + timedelta(seconds=overlap_seconds)
    session.add(issued.row)
    await audit(session, actor, "key.rotate", key_id, request_id, successor=issued.row.key_id)
    await session.commit()
    await _write_row(redis, issued.row)
    await _write_row(redis, old)
    return issued


async def revoke_key(
    session: AsyncSession,
    redis: Redis,
    *,
    key_id: str,
    scope: str,
    actor: str,
    request_id: str | None,
) -> list[str]:
    if scope not in ("lineage", "key"):
        raise ApiError(422, "invalid_scope", "scope must be 'lineage' or 'key'.")
    key = await session.get(ApiKey, key_id)
    if key is None:
        raise not_found("The key")
    if scope == "lineage":
        result = await session.execute(
            select(ApiKey).where(ApiKey.lineage_id == key.lineage_id, ApiKey.state != "revoked")
        )
        targets = list(result.scalars())
    else:
        targets = [key] if key.state != "revoked" else []
    if not targets:
        return []
    now = utcnow()
    # Tombstone first, so the next request on any instance is refused at once (design 9.4).
    for row in targets:
        await write_key_record(
            redis,
            key_id=row.key_id,
            org_id=row.org_id,
            lineage_id=row.lineage_id,
            state="revoked",
            key_digest=row.digest,
            pepper_version=row.pepper_version,
            retire_at=row.retire_at,
            expires_at=row.expires_at,
            notice=_notice(row),
        )
    try:
        for row in targets:
            row.state = "revoked"
            row.revoked_at = now
            row.revoked_by = actor
        await audit(session, actor, "key.revoke", key_id, request_id, scope=scope, count=len(targets))
        await session.commit()
    except Exception as exc:
        await session.rollback()
        raise unavailable(
            "revocation_pending", "The revocation is applied but not yet recorded. Repeat the command."
        ) from exc
    return [row.key_id for row in targets]


async def change_plan(
    session: AsyncSession,
    redis: Redis,
    *,
    org_id: str,
    plan_name: str,
    confirm_over_quota: bool,
    actor: str,
    request_id: str | None,
) -> PlanVersion:
    org = await get_org(session, org_id)
    target = await latest_plan_version(session, plan_name)
    period = period_of(utcnow())
    used, _ = await period_usage(session, org_id, period)
    if target.monthly_quota < used and not confirm_over_quota:
        raise conflict(
            "would_exceed_quota",
            "This plan allowance is below usage already recorded this month. Confirm to apply it anyway.",
            used=used,
            new_quota=target.monthly_quota,
        )
    now = utcnow()
    current = await session.execute(
        select(OrgPlanHistory).where(OrgPlanHistory.org_id == org_id, OrgPlanHistory.effective_to.is_(None))
    )
    for row in current.scalars():
        row.effective_to = now
    org.plan_name = target.plan_name
    org.plan_version_id = target.id
    session.add(
        OrgPlanHistory(
            org_id=org_id,
            plan_version_id=target.id,
            effective_from=now,
            changed_by=actor,
            reason="plan change",
        )
    )
    await audit(session, actor, "org.plan", org_id, request_id, plan=plan_name, version=target.version)
    await session.commit()
    await write_org_plan(redis, org_id, target)
    return target


async def unblock_org(
    session: AsyncSession, redis: Redis, *, org_id: str, actor: str, request_id: str | None
) -> None:
    await get_org(session, org_id)
    await redis.hset(redis_keys.abuse(org_id), "blocked_until", 0)
    session.add(AbuseEvent(org_id=org_id, kind="unblock", actor=actor, request_id=request_id))
    await audit(session, actor, "org.unblock", org_id, request_id)
    await session.commit()


async def period_usage(session: AsyncSession, org_id: str, period: int) -> tuple[int, int]:
    """Served calls and amount in paise for one period, read from the ledger (the only source of truth)."""
    result = await session.execute(
        select(
            func.coalesce(func.sum(UsageEvent.cost), 0), func.coalesce(func.sum(UsageEvent.amount_paise), 0)
        ).where(UsageEvent.org_id == org_id, UsageEvent.period == period, UsageEvent.status == "served")
    )
    calls, amount = result.one()
    return int(calls), int(amount)


async def record_usage(
    sessions: SessionProvider,
    redis: Redis,
    *,
    request_id: str,
    org_id: str,
    key_id: str,
    admitted_at: datetime,
    period: int,
    route: str,
    cost: int,
    unit_price_paise: int,
    plan_version_id: int,
    idempotency_key: str | None,
) -> None:
    """One committed ledger row per served billable request.

    Called before the response is sent (design D-10).
    """
    async with sessions() as session:
        session.add(
            UsageEvent(
                request_id=request_id,
                org_id=org_id,
                key_id=key_id,
                admitted_at=admitted_at,
                period=period,
                route=route,
                cost=cost,
                unit_price_paise=unit_price_paise,
                amount_paise=cost * unit_price_paise,
                status="served",
                plan_version_id=plan_version_id,
                degraded=False,
                idempotency_key=idempotency_key,
            )
        )
        await session.commit()
    # Only after the commit, so the counter can lag the ledger after a crash but never run ahead of it.
    key = redis_keys.served(org_id, period)
    async with redis.pipeline(transaction=True) as pipe:
        pipe.hincrby(key, "calls", cost)
        pipe.hincrby(key, "amount_paise", cost * unit_price_paise)
        pipe.expire(key, COUNTER_TTL_SECONDS)
        await pipe.execute()


async def record_abuse(
    sessions: SessionProvider,
    *,
    org_id: str,
    kind: str,
    strike: int | None,
    blocked_until: datetime | None,
    request_id: str | None,
) -> None:
    async with sessions() as session:
        session.add(
            AbuseEvent(
                org_id=org_id,
                kind=kind,
                strike=strike,
                blocked_until=blocked_until,
                request_id=request_id,
                actor="system",
            )
        )
        await session.commit()


async def upgrade_key_digest(
    sessions: SessionProvider,
    redis: Redis,
    *,
    key_id: str,
    from_version: int,
    to_version: int,
    new_digest: str,
) -> bool:
    """Re-digest a key under the current pepper after a successful check. Conditional, so it happens once."""
    statement = (
        update(ApiKey)
        .where(ApiKey.key_id == key_id, ApiKey.pepper_version == from_version)
        .values(digest=new_digest, pepper_version=to_version)
    )
    async with sessions() as session:
        result = cast("CursorResult[Any]", await session.execute(statement))
        if result.rowcount != 1:
            await session.rollback()
            return False
        await session.commit()
        row = await session.get(ApiKey, key_id)
    if row is None:
        return False
    await write_key_record(
        redis,
        key_id=row.key_id,
        org_id=row.org_id,
        lineage_id=row.lineage_id,
        state=row.state,
        key_digest=row.digest,
        pepper_version=row.pepper_version,
        retire_at=row.retire_at,
        expires_at=row.expires_at,
        notice=_notice(row),
    )
    return True


async def referenced_pepper_count(sessions: SessionProvider, version: int) -> int:
    async with sessions() as session:
        count = await session.scalar(
            select(func.count()).select_from(ApiKey).where(ApiKey.pepper_version == version)
        )
    return int(count or 0)


async def usage_report(
    session: AsyncSession,
    org_id: str,
    *,
    start: datetime,
    end: datetime,
    granularity: str,
) -> dict[str, Any]:
    if granularity not in ("hour", "day"):
        raise ApiError(422, "invalid_granularity", "granularity must be 'hour' or 'day'.")
    bucket = func.date_trunc(granularity, UsageEvent.admitted_at)
    window = (
        UsageEvent.org_id == org_id,
        UsageEvent.admitted_at >= start,
        UsageEvent.admitted_at < end,
        UsageEvent.status == "served",
    )
    series_rows = await session.execute(
        select(bucket, func.sum(UsageEvent.cost), func.sum(UsageEvent.amount_paise))
        .where(*window)
        .group_by(bucket)
        .order_by(bucket)
    )
    by_key_rows = await session.execute(
        select(UsageEvent.key_id, ApiKey.label, func.sum(UsageEvent.cost))
        .join(ApiKey, ApiKey.key_id == UsageEvent.key_id)
        .where(*window)
        .group_by(UsageEvent.key_id, ApiKey.label)
        .order_by(UsageEvent.key_id)
    )
    total_calls, total_amount = (0, 0)
    series: list[dict[str, Any]] = []
    for bucket_start, calls, amount in series_rows.all():
        total_calls += int(calls)
        total_amount += int(amount)
        series.append(
            {"bucket_start": bucket_start.isoformat(), "calls": int(calls), "amount_paise": int(amount)}
        )
    by_key = [{"key_id": k, "label": label, "calls": int(calls)} for k, label, calls in by_key_rows.all()]
    return {
        "from": start.isoformat(),
        "to": end.isoformat(),
        "granularity": granularity,
        "calls": total_calls,
        "amount_paise": total_amount,
        "series": series,
        "by_key": by_key,
    }
