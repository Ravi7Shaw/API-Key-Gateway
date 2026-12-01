"""HTTP surface: the contract endpoints, the console API, and health checks."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from importlib import resources
from time import perf_counter
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError, OperationalError

from quotes_api import redis_keys
from quotes_api.admission import (
    CODE_ADMITTED,
    CODE_BLOCKED,
    CODE_EXPIRED,
    CODE_INVALID,
    CODE_NEED_KEY,
    CODE_NEED_ORG,
    CODE_NEED_SEED,
    CODE_QUOTA,
    CODE_RATE_LIMITED,
    CODE_REVOKED,
    Admission,
    AdmissionScript,
)
from quotes_api.catalog import default_instrument, find_instrument, quote_for
from quotes_api.config import Settings, load_settings
from quotes_api.db import SessionProvider, database_url, make_engine
from quotes_api.dev_rotation import dev_rotation_tick
from quotes_api.errors import ApiError, not_found, unavailable
from quotes_api.fake_data import seed_demo_customers
from quotes_api.keys import ParsedKey, digest, parse_key
from quotes_api.models import AbuseEvent, ApiKey, Developer, Operator, Organization, PlanVersion, UsageEvent
from quotes_api.observability import LOG, Metrics, configure_logging
from quotes_api.passwords import MINIMUM_LENGTH, hash_password, verify_password
from quotes_api.secret_store import SecretManager, SigningPepper
from quotes_api.service import (
    MAX_LIVE_KEYS_PER_ORG,
    change_plan,
    create_key,
    create_org,
    get_org,
    load_key_into_redis,
    load_org_into_redis,
    period_bounds,
    period_of,
    period_usage,
    record_abuse,
    record_usage,
    referenced_pepper_count,
    request_replacement,
    revoke_key,
    rotate_key,
    unblock_org,
    upgrade_key_digest,
    usage_report,
    utcnow,
)
from quotes_api.stream import UsagePusher, publish_event
from quotes_api.stream import router as stream_router
from quotes_api.usage_queue import ServedCall, UsageQueue
from quotes_api.vault import DbCredential

log = logging.getLogger("quotes_api")
IDEMPOTENCY_TTL_SECONDS = 86400
IDEMPOTENCY_RUNNING_TTL_SECONDS = 60  # a crashed attempt must not block retries for a day
TEST_CLOCK_HEADER = "x-quotes-test-now-ms"
HEALTH_PATHS = ("/healthz", "/readyz")
DASHBOARD_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def _static(name: str) -> str:
    return resources.files("quotes_api").joinpath("static", name).read_text(encoding="utf-8")


def _minutes_left(expires_at: datetime | None, now: datetime) -> float | None:
    if expires_at is None:
        return None
    return round((expires_at - now).total_seconds() / 60, 1)


def _key_view(key: ApiKey, now: datetime) -> dict[str, Any]:
    return {
        "key_id": key.key_id,
        "label": key.label,
        "state": key.state,
        "last4": key.last4,
        "managed": key.managed,
        "created_at": _iso(key.created_at),
        "expires_at": _iso(key.expires_at) if key.expires_at else None,
        "minutes_remaining": _minutes_left(key.expires_at, now),
        "retire_at": _iso(key.retire_at) if key.retire_at else None,
        "replacement_pending": key.replacement_requested_at is not None and key.state == "retiring",
    }


SELF_ROTATIONS_PER_LINEAGE_PER_HOUR = 6  # design 9.1
SESSION_COOKIE = "quotes_session"
DEV_SESSION_COOKIE = "quotes_dev_session"
ALLOWED_KEY_TTLS = (3600, 86400, 2592000, None)
SESSION_SECONDS = 8 * 3600
LOGIN_FAILURES_ALLOWED = 5
LOGIN_LOCK_SECONDS = 900
DASHBOARD_HEADER = "x-requested-with"
DASHBOARD_HEADER_VALUE = "dashboard"
DUMMY_PASSWORD_HASH = hash_password("not-a-real-password-just-timing")
_BACKGROUND: set[asyncio.Task[Any]] = set()


def _spawn(awaitable: Awaitable[Any]) -> None:
    """Run work after the response. The task is kept referenced until it finishes."""
    task: asyncio.Task[Any] = asyncio.ensure_future(awaitable)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


@dataclass
class AppState:
    settings: Settings
    sessions: SessionProvider
    redis: Redis
    admission: AdmissionScript
    pusher: UsagePusher
    secrets: SecretManager
    usage_queue: UsageQueue | None = None


class OrgCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    plan: str = Field(min_length=1, max_length=32)


class PlanChange(BaseModel):
    plan: str = Field(min_length=1, max_length=32)
    confirm_over_quota: bool = False


class KeyCreate(BaseModel):
    org_id: str | None = None
    org_name: str | None = Field(default=None, max_length=200)
    plan: str | None = None
    label: str = Field(default="", max_length=120)
    managed: bool = False
    ttl_seconds: int | None = Field(default=None, ge=3600)


class RevokeBody(BaseModel):
    scope: str = "lineage"


class DeveloperSignup(BaseModel):
    company: str = Field(min_length=2, max_length=200)
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=MINIMUM_LENGTH, max_length=200)


class DeveloperLogin(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class DeveloperKey(BaseModel):
    label: str = Field(default="developer", min_length=1, max_length=120)
    ttl_seconds: int | None = None


class DeveloperCreate(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    org_id: str = Field(min_length=1, max_length=32)
    password: str | None = Field(default=None, min_length=MINIMUM_LENGTH, max_length=200)


class LoginBody(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=200)


class OperatorCreate(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str | None = Field(default=None, min_length=MINIMUM_LENGTH, max_length=200)


class DeleteBody(BaseModel):
    replace: bool = False
    overlap_seconds: int = Field(default=900, ge=300, le=3600)


def _state(request: Request) -> AppState:
    state: AppState = request.app.state.quotes
    return state


def _text(value: bytes | str) -> str:
    return value.decode("utf-8") if isinstance(value, bytes) else value


def _request_id(request: Request) -> str:
    supplied = request.headers.get("x-request-id", "")
    if 0 < len(supplied) <= 64 and all(c.isalnum() or c in "-_" for c in supplied):
        return supplied
    return uuid.uuid4().hex


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ms_to_datetime(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def _parse_api_key(request: Request) -> ParsedKey:
    header = request.headers.get("authorization", "")
    raw = header[len("Bearer ") :] if header.startswith("Bearer ") else request.headers.get("x-api-key")
    parsed = parse_key(raw)
    if parsed is None:
        raise ApiError(401, "invalid_key", "The API key is missing or malformed.")
    return parsed


def _session_key(token: str) -> str:
    """Sessions are stored under a digest of the token, so the token itself is never kept."""
    return f"op:session:{hashlib.sha256(token.encode('utf-8')).hexdigest()}"


def _require_dashboard_header(request: Request) -> None:
    """A browser cannot add this header to a request from another site without a preflight check.

    So requiring it blocks forged requests.
    """
    if request.headers.get(DASHBOARD_HEADER) != DASHBOARD_HEADER_VALUE:
        raise ApiError(403, "csrf_refused", "This request must come from the dashboard.")


async def _require_admin(request: Request, state: AppState) -> str:
    """Return who is acting: the matching operator entry, or the operator who is signed in.

    The credential or session token itself is never recorded.
    """
    supplied = request.headers.get("x-admin-token", "")
    if supplied:
        label = state.secrets.operator_label(supplied)
        if label is None:
            raise ApiError(
                401, "invalid_admin_credential", "The admin credential is missing, wrong or expired."
            )
        return label
    token = request.cookies.get(SESSION_COOKIE, "")
    raw = await state.redis.get(_session_key(token)) if token else None
    if raw is None:
        raise ApiError(401, "invalid_admin_credential", "The admin credential is missing, wrong or expired.")
    if request.method not in ("GET", "HEAD"):
        _require_dashboard_header(request)
    return f"operator:{_text(raw)}"


def _dev_session_key(token: str) -> str:
    return f"dev:session:{hashlib.sha256(token.encode('utf-8')).hexdigest()}"


def _normalise_email(raw: str) -> str:
    email = raw.strip().lower()
    if "@" not in email or email.startswith("@") or email.endswith("@") or len(email) > 254:
        raise ApiError(422, "invalid_email", "Enter an email address such as name@example.com.")
    return email


def _escape_like(term: str) -> str:
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _test_clock(request: Request, state: AppState) -> int | None:
    """A test clock is honoured only when the service runs in test mode (design 7.3)."""
    raw = request.headers.get(TEST_CLOCK_HEADER)
    if raw is None or not state.settings.test_clock_allowed:
        return None
    return int(raw)


async def _admit(
    request: Request, state: AppState, parsed: ParsedKey, *, mode: str, cost: int
) -> tuple[Admission, list[tuple[int, str]]]:
    candidates = state.secrets.digests_for(parsed.secret)
    digests = [value for _, value in candidates]
    record = redis_keys.key_record(parsed.key_id)
    clock = _test_clock(request, state)
    for _ in range(4):
        adm = await state.admission.run(
            mode=mode, key_record=record, now_override_ms=clock, cost=cost, digests=digests
        )
        if adm.code == CODE_NEED_KEY:
            async with state.sessions() as session:
                row = await load_key_into_redis(session, state.redis, parsed.key_id)
            if row is None:
                return Admission(code=CODE_INVALID, values=()), candidates
            continue
        if adm.code == CODE_NEED_ORG:
            raw_org = await state.redis.hget(record, "org")
            if raw_org is None:
                return Admission(code=CODE_INVALID, values=()), candidates
            async with state.sessions() as session:
                loaded = await load_org_into_redis(session, state.redis, _text(raw_org))
            if not loaded:
                return Admission(code=CODE_INVALID, values=()), candidates
            continue
        if adm.code == CODE_NEED_SEED:
            raw_org = await state.redis.hget(record, "org")
            if raw_org is None:
                return Admission(code=CODE_INVALID, values=()), candidates
            await _seed_counter(state, _text(raw_org), adm.value(0))
            continue
        if adm.code == CODE_ADMITTED:
            await _upgrade_if_old(state, parsed, candidates, adm)
        return adm, candidates
    return Admission(code=CODE_INVALID, values=()), candidates


async def _upgrade_if_old(
    state: AppState, parsed: ParsedKey, candidates: list[tuple[int, str]], adm: Admission
) -> None:
    """A key checked under an older pepper version gets a digest under the current one (design 5.5.6)."""
    matched = adm.value(9)
    if matched <= 0:
        return
    version, _ = candidates[matched - 1]
    current: SigningPepper = state.secrets.signing_pepper()
    if version == current.version:
        return
    upgraded = digest(current.secret.encode("utf-8"), parsed.secret)
    _spawn(
        upgrade_key_digest(
            state.sessions,
            state.redis,
            key_id=parsed.key_id,
            from_version=version,
            to_version=current.version,
            new_digest=upgraded,
        )
    )


async def _seed_counter(state: AppState, org_id: str, period: int) -> None:
    """Rebuild a lost monthly counter from the ledger. HSETNX, so a concurrent seeder never overwrites."""
    async with state.sessions() as session:
        used, _ = await period_usage(session, org_id, period)
    key = redis_keys.quota(org_id, period)
    await state.redis.hsetnx(key, "admitted", used)
    await state.redis.hsetnx(key, "refunded", 0)


def _auth_error(adm: Admission) -> ApiError | None:
    if adm.code == CODE_INVALID:
        return ApiError(401, "invalid_key", "The API key is not valid.")
    if adm.code == CODE_REVOKED:
        return ApiError(401, "key_revoked", "This API key has been revoked.")
    if adm.code == CODE_EXPIRED:
        return ApiError(401, "key_expired", "This API key has expired.")
    return None


async def _org_of_key(state: AppState, key_id: str) -> str:
    raw_org = await state.redis.hget(redis_keys.key_record(key_id), "org")
    if raw_org is None:
        raise ApiError(401, "invalid_key", "The API key is not valid.")
    return _text(raw_org)


async def _refund(state: AppState, org_id: str, period: int) -> None:
    await state.redis.hincrby(redis_keys.quota(org_id, period), "refunded", 1)


async def _rejection(
    state: AppState, adm: Admission, parsed: ParsedKey, request_id: str, now_ms: int
) -> ApiError:
    auth = _auth_error(adm)
    if auth is not None:
        return auth
    if adm.code == CODE_RATE_LIMITED:
        retry_s = max(1, math.ceil(adm.value(0) / 1000))
        strikes = adm.value(1)
        new_strike = adm.value(2) == 1
        org_id = await _org_of_key(state, parsed.key_id)
        if new_strike:
            await publish_event(state.redis, org_id, "abuse.warning", {"strike": strikes, "of": 3})
            await record_abuse(
                state.sessions,
                org_id=org_id,
                kind="warning",
                strike=strikes,
                blocked_until=None,
                request_id=request_id,
            )
        headers = {"Retry-After": str(retry_s), "RateLimit-Remaining": "0", "RateLimit-Reset": str(retry_s)}
        if strikes > 0:
            headers["X-Abuse-Warning"] = f"strike={strikes} of 3"
        return ApiError(
            429,
            "rate_limited",
            "Request rate exceeded for this organisation.",
            headers=headers,
            body={"retry_after_seconds": retry_s, "warnings_remaining": max(0, 3 - strikes)},
        )
    if adm.code == CODE_BLOCKED:
        retry_s = max(1, math.ceil(adm.value(0) / 1000))
        blocked_until = _ms_to_datetime(adm.value(1))
        if adm.value(2) == 1:
            org_id = await _org_of_key(state, parsed.key_id)
            await publish_event(state.redis, org_id, "abuse.blocked", {"retry_after_seconds": retry_s})
            await record_abuse(
                state.sessions,
                org_id=org_id,
                kind="block",
                strike=4,
                blocked_until=blocked_until,
                request_id=request_id,
            )
        return ApiError(
            429,
            "abuse_blocked",
            "This organisation is temporarily blocked for sending too many rejected requests.",
            headers={"Retry-After": str(retry_s)},
            body={"retry_after_seconds": retry_s, "blocked_until": _iso(blocked_until)},
        )
    if adm.code == CODE_QUOTA:
        retry_s = max(1, math.ceil((adm.value(0) - now_ms) / 1000))
        return ApiError(
            429,
            "quota_exceeded",
            "The monthly allowance is used. It resets at the time below.",
            headers={"Retry-After": str(retry_s)},
            body={"retry_after_seconds": retry_s, "resets_at": _iso(_ms_to_datetime(adm.value(0)))},
        )
    return ApiError(
        503,
        "limiter_unexpected",
        "The admission check could not decide. Retry shortly.",
        headers={"Retry-After": "2"},
    )


def _notice_headers(adm: Admission | None) -> dict[str, str]:
    """Tell the holder to replace its key. Its client does this itself, using the key it still has."""
    if adm is not None and adm.value(10) == 1:
        return {"X-Key-Notice": "replace-requested"}
    return {}


def _admission_headers(adm: Admission) -> dict[str, str]:
    rate = adm.value(7)
    burst = adm.value(8)
    reset_s = 0 if rate == 0 else math.ceil(max(0, burst * 1000 - adm.value(0)) / (rate * 1000))
    return {
        "RateLimit-Limit": str(rate),
        "RateLimit-Remaining": str(adm.value(0) // 1000),
        "RateLimit-Reset": str(reset_s),
        **_notice_headers(adm),
    }


def _parse_time(raw: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ApiError(422, "invalid_time", f"'{raw}' is not an ISO 8601 time.") from exc
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def create_app(settings: Settings | None = None) -> FastAPI:
    cfg = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        sessions = SessionProvider()
        redis: Redis = Redis.from_url(cfg.redis_url, decode_responses=True)

        async def install_database(credential: DbCredential) -> None:
            url = database_url(cfg.database_host, cfg.database_port, cfg.database_name, credential)
            await sessions.install(make_engine(url))

        async def retired(version: int) -> bool:
            return await referenced_pepper_count(sessions, version) == 0

        secret_manager = SecretManager(cfg.vault, cfg.environment, install_database, retired)
        pusher = UsagePusher(redis, sessions, cfg.usage_push_interval_seconds)
        usage_queue = UsageQueue(cfg.rabbitmq_url) if cfg.usage_transport == "rabbitmq" else None
        app.state.quotes = AppState(
            settings=cfg,
            sessions=sessions,
            redis=redis,
            admission=AdmissionScript(redis),
            pusher=pusher,
            secrets=secret_manager,
            usage_queue=usage_queue,
        )
        secrets_task = asyncio.create_task(secret_manager.run())

        async def consume_usage_when_ready() -> None:
            if usage_queue is None:
                return
            await secret_manager.ready_event.wait()
            await usage_queue.run(sessions, redis)

        usage_task = asyncio.create_task(consume_usage_when_ready())

        async def seed_when_ready() -> None:
            await secret_manager.ready_event.wait()
            try:
                created = await seed_demo_customers(sessions, secret_manager.signing_pepper(), cfg.fake_rows)
                log.info("demonstration customers created: %d", created)
            except Exception:
                log.exception("demonstration customers were not created")

        seed_task = asyncio.create_task(seed_when_ready())

        async def rotate_development_keys() -> None:
            await secret_manager.ready_event.wait()
            interval = cfg.dev_rotation_seconds
            while True:
                await asyncio.sleep(interval)
                try:
                    replaced, revoked = await dev_rotation_tick(sessions, redis, interval)
                    if replaced or revoked:
                        log.info(
                            "development rotation: %d keys asked to replace, %d expired keys revoked",
                            replaced,
                            revoked,
                        )
                except Exception:
                    log.exception("the development key rotation step failed")

        rotator_task = asyncio.create_task(rotate_development_keys()) if cfg.dev_rotation_seconds else None
        try:
            yield
        finally:
            if rotator_task is not None:
                rotator_task.cancel()
            seed_task.cancel()
            usage_task.cancel()
            if usage_queue is not None:
                await usage_queue.close()
            secrets_task.cancel()
            await asyncio.gather(seed_task, secrets_task, return_exceptions=True)
            await secret_manager.stop()
            await pusher.close()
            await redis.aclose()
            await sessions.close()

    app = FastAPI(title="Quotes API access control", version="0.2.0", lifespan=lifespan)
    app.include_router(stream_router)
    app.state.metrics = Metrics()
    configure_logging(cfg.log_level, cfg.log_file or None)

    @app.middleware("http")
    async def record_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        """One log line and one metric sample per request. Only route templates become labels, so the
        label set stays small however many customers there are."""
        started = perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            elapsed = perf_counter() - started
            route_obj = request.scope.get("route")
            route = str(getattr(route_obj, "path", "unmatched"))
            app.state.metrics.observe_request(request.method, route, status, elapsed)
            LOG.info(
                "request method=%s route=%s status=%d ms=%.2f request_id=%s",
                request.method,
                route,
                status,
                elapsed * 1000,
                request.headers.get("x-request-id", "-")[:64],
            )

    @app.get("/", include_in_schema=False)
    async def landing() -> HTMLResponse:
        return HTMLResponse(_static("landing.html"), headers=DASHBOARD_HEADERS)

    @app.get("/metrics", include_in_schema=False)
    async def metrics_endpoint(request: Request) -> Response:
        """Counts and timings for this process. Needs the operator credential or a signed-in operator."""
        state = _state(request)
        await _require_admin(request, state)
        return Response(
            request.app.state.metrics.render(), media_type="text/plain; version=0.0.4; charset=utf-8"
        )

    @app.middleware("http")
    async def require_secrets(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        state: AppState | None = getattr(app.state, "quotes", None)
        if state is not None and not state.secrets.ready and request.url.path not in HEALTH_PATHS:
            return JSONResponse(
                ApiError(503, "not_ready", "The service is loading its secrets. Retry shortly.").envelope(),
                status_code=503,
                headers={"Retry-After": "2"},
            )
        return await call_next(request)

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        headers = dict(exc.headers)
        headers.setdefault("X-Request-Id", _request_id(request))
        return JSONResponse(exc.envelope(), status_code=exc.status, headers=headers)

    @app.exception_handler(RedisError)
    async def _redis_down(request: Request, exc: RedisError) -> JSONResponse:
        log.error("redis unavailable: %s", type(exc).__name__)
        return JSONResponse(
            ApiError(
                503, "limiter_unavailable", "The limiter is unavailable. Nothing was charged."
            ).envelope(),
            status_code=503,
            headers={"Retry-After": "5", "X-Request-Id": _request_id(request)},
        )

    @app.exception_handler(OperationalError)
    async def _db_down(request: Request, exc: OperationalError) -> JSONResponse:
        log.error("database unavailable: %s", type(exc.orig).__name__)
        return JSONResponse(
            ApiError(503, "database_unavailable", "The database is unavailable. Retry shortly.").envelope(),
            status_code=503,
            headers={"Retry-After": "5", "X-Request-Id": _request_id(request)},
        )

    # ------------------------------------------------------------------ health

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz(request: Request) -> JSONResponse:
        state = _state(request)
        if not state.secrets.ready:
            return JSONResponse({"status": "loading secrets"}, status_code=503, headers={"Retry-After": "2"})
        try:
            async with state.sessions() as session:
                await session.execute(text("SELECT 1"))
            await state.redis.ping()
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503, headers={"Retry-After": "5"})
        return JSONResponse({"status": "ok"})

    # --------------------------------------------------------- contract: quote

    @app.get("/v1/quote")
    async def get_quote(request: Request, symbol: str | None = None) -> JSONResponse:
        state = _state(request)
        request_id = _request_id(request)
        timings: dict[str, float] = {}
        started = perf_counter()
        parsed = _parse_api_key(request)
        idem = request.headers.get("idempotency-key")
        placeholder_key: str | None = None

        if idem is not None:
            if len(idem) > 128:
                raise ApiError(
                    422, "invalid_idempotency_key", "Idempotency-Key must be at most 128 characters."
                )
            verified, _ = await _admit(request, state, parsed, mode="verify", cost=1)
            auth = _auth_error(verified)
            if auth is not None:
                raise auth
            org_id = await _org_of_key(state, parsed.key_id)
            placeholder_key = redis_keys.idempotency(org_id, hashlib.sha256(idem.encode("utf-8")).hexdigest())
            if not await state.redis.set(
                placeholder_key, "running", nx=True, ex=IDEMPOTENCY_RUNNING_TTL_SECONDS
            ):
                stored = await state.redis.get(placeholder_key)
                if stored is None or stored == "running":
                    raise ApiError(
                        409, "request_in_progress", "A request with this Idempotency-Key is still running."
                    )
                return JSONResponse(
                    json.loads(stored), headers={"Idempotent-Replay": "true", "X-Request-Id": request_id}
                )

        admit_started = perf_counter()
        adm, _ = await _admit(request, state, parsed, mode="charge", cost=1)
        timings["admit"] = (perf_counter() - admit_started) * 1000
        if adm.code != CODE_ADMITTED:
            if placeholder_key is not None:
                await state.redis.delete(placeholder_key)
            raise await _rejection(state, adm, parsed, request_id, int(utcnow().timestamp() * 1000))

        period = adm.value(4)
        plan_version_id = adm.value(5)
        unit_price = adm.value(6)
        org_id = await _org_of_key(state, parsed.key_id)
        instrument = find_instrument(symbol) if symbol else default_instrument()
        if instrument is None:
            await _refund(state, org_id, period)
            if placeholder_key is not None:
                await state.redis.delete(placeholder_key)
            raise ApiError(404, "symbol_not_found", "No instrument matches that symbol.")

        now = utcnow()
        body: dict[str, Any] = {**quote_for(instrument, now).as_dict(), "request_id": request_id}

        ledger_started = perf_counter()
        if state.usage_queue is not None:
            recording = state.usage_queue.publish(
                ServedCall(
                    request_id=request_id,
                    org_id=org_id,
                    key_id=parsed.key_id,
                    admitted_at=now.isoformat(),
                    period=period,
                    route="GET /v1/quote",
                    cost=1,
                    unit_price_paise=unit_price,
                    plan_version_id=plan_version_id,
                    idempotency_key=idem,
                )
            )
        else:
            recording = record_usage(
                state.sessions,
                state.redis,
                request_id=request_id,
                org_id=org_id,
                key_id=parsed.key_id,
                admitted_at=now,
                period=period,
                route="GET /v1/quote",
                cost=1,
                unit_price_paise=unit_price,
                plan_version_id=plan_version_id,
                idempotency_key=idem,
            )
        commit = asyncio.create_task(recording)
        try:
            await asyncio.shield(commit)
        except IntegrityError as exc:
            await _refund(state, org_id, period)
            raise ApiError(
                409, "already_billed", "This request was already served. Its response was lost."
            ) from exc
        except Exception as exc:
            log.error("ledger commit failed for request %s: %s", request_id, type(exc).__name__)
            await _refund(state, org_id, period)
            if placeholder_key is not None:
                await state.redis.delete(placeholder_key)
            raise unavailable(
                "ledger_unavailable", "The usage record could not be saved. Nothing was charged."
            ) from exc
        timings["ledger"] = (perf_counter() - ledger_started) * 1000

        if placeholder_key is not None:
            await state.redis.set(placeholder_key, json.dumps(body), ex=IDEMPOTENCY_TTL_SECONDS)
        state.pusher.schedule(org_id)

        timings["total"] = (perf_counter() - started) * 1000
        server_timing = ", ".join(f"{name};dur={value:.3f}" for name, value in timings.items())
        headers = {**_admission_headers(adm), "X-Request-Id": request_id, "Server-Timing": server_timing}
        return JSONResponse(body, headers=headers)

    # ------------------------------------------------------------ usage

    @app.get("/v1/key/status")
    async def key_status(request: Request) -> JSONResponse:
        state = _state(request)
        parsed = _parse_api_key(request)
        adm, _ = await _admit(request, state, parsed, mode="verify", cost=0)
        auth = _auth_error(adm)
        if auth is not None:
            raise auth
        async with state.sessions() as session:
            row = await session.get(ApiKey, parsed.key_id)
            if row is None:
                raise ApiError(401, "invalid_key", "The API key is not valid.")
            body = {
                "key_id": row.key_id,
                "org_id": row.org_id,
                "state": row.state,
                "expires_at": _iso(row.expires_at) if row.expires_at else None,
                "retire_at": _iso(row.retire_at) if row.retire_at else None,
                "replacement_requested": row.replacement_requested_at is not None,
            }
        return JSONResponse(body, headers=_notice_headers(adm))

    async def _usage_scope(
        request: Request, state: AppState, org_param: str | None
    ) -> tuple[str, Admission | None]:
        if request.headers.get("x-admin-token") is not None:
            await _require_admin(request, state)
            if not org_param:
                raise ApiError(
                    422, "org_id_required", "Admin requests must name the organisation with org_id."
                )
            return org_param, None
        parsed = _parse_api_key(request)
        adm, _ = await _admit(request, state, parsed, mode="verify", cost=0)
        auth = _auth_error(adm)
        if auth is not None:
            raise auth
        return await _org_of_key(state, parsed.key_id), adm

    @app.get("/usage")
    async def usage(
        request: Request,
        from_: str | None = Query(default=None, alias="from"),
        to: str | None = None,
        granularity: str = "day",
        org_id: str | None = None,
    ) -> JSONResponse:
        state = _state(request)
        scope_org, scope_adm = await _usage_scope(request, state, org_id)
        period = period_of(utcnow())
        period_start, period_end = period_bounds(period)
        start = _parse_time(from_) if from_ else period_start
        end = _parse_time(to) if to else utcnow()
        async with state.sessions() as session:
            org = await get_org(session, scope_org)
            version = await session.get(PlanVersion, org.plan_version_id)
            if version is None:
                raise not_found("The plan")
            used, amount = await period_usage(session, scope_org, period)
            report = await usage_report(session, scope_org, start=start, end=end, granularity=granularity)
        body = {
            "org_id": scope_org,
            "plan": {
                "name": version.plan_name,
                "version": version.version,
                "rate_per_sec": version.rate_per_sec,
                "burst": version.burst,
                "monthly_quota": version.monthly_quota,
                "price_per_call_paise": version.price_per_call_paise,
            },
            "period": {"start": _iso(period_start), "end": _iso(period_end)},
            "used": used,
            "remaining": max(0, version.monthly_quota - used),
            "amount_paise": amount,
            "currency": "INR",
            "resets_at": _iso(period_end),
            "window": report,
            "as_of": _iso(utcnow()),
        }
        return JSONResponse(body, headers=_notice_headers(scope_adm))

    @app.post("/v1/usage/stream-ticket")
    async def stream_ticket(request: Request, org_id: str | None = None) -> dict[str, Any]:
        state = _state(request)
        if request.headers.get("x-admin-token") is not None:
            await _require_admin(request, state)
            if not org_id:
                raise ApiError(
                    422, "org_id_required", "Admin requests must name the organisation with org_id."
                )
            scope_org, key_id = org_id, "admin"
        else:
            parsed = _parse_api_key(request)
            adm, _ = await _admit(request, state, parsed, mode="verify", cost=0)
            auth = _auth_error(adm)
            if auth is not None:
                raise auth
            scope_org, key_id = await _org_of_key(state, parsed.key_id), parsed.key_id
        ticket = secrets.token_urlsafe(32)
        await state.redis.set(
            redis_keys.ticket(hashlib.sha256(ticket.encode("ascii")).hexdigest()),
            json.dumps({"org": scope_org, "key_id": key_id}),
            ex=state.settings.ticket_ttl_seconds,
        )
        return {"ticket": ticket, "expires_in": state.settings.ticket_ttl_seconds, "single_use": True}

    # ------------------------------------------------------------ console: orgs

    @app.post("/admin/orgs", status_code=201)
    async def admin_create_org(request: Request, body: OrgCreate) -> dict[str, Any]:
        state = _state(request)
        actor = await _require_admin(request, state)
        async with state.sessions() as session:
            org = await create_org(
                session,
                state.redis,
                name=body.name,
                plan_name=body.plan,
                actor=actor,
                request_id=_request_id(request),
            )
            version = await session.get(PlanVersion, org.plan_version_id)
        return {
            "id": org.id,
            "name": org.name,
            "status": org.status,
            "plan": body.plan,
            "plan_version": version.version if version else None,
        }

    @app.get("/admin/orgs/{org_id}")
    async def admin_get_org(request: Request, org_id: str) -> dict[str, Any]:
        state = _state(request)
        await _require_admin(request, state)
        period = period_of(utcnow())
        async with state.sessions() as session:
            org = await get_org(session, org_id)
            version = await session.get(PlanVersion, org.plan_version_id)
            used, amount = await period_usage(session, org_id, period)
        blocked_raw = await state.redis.hget(redis_keys.abuse(org_id), "blocked_until")
        blocked_until = int(blocked_raw) if blocked_raw else 0
        return {
            "id": org.id,
            "name": org.name,
            "status": org.status,
            "plan": version.plan_name if version else None,
            "plan_version": version.version if version else None,
            "used_this_period": used,
            "amount_paise_this_period": amount,
            "blocked": blocked_until > int(utcnow().timestamp() * 1000),
            "blocked_until": _iso(_ms_to_datetime(blocked_until)) if blocked_until else None,
        }

    @app.put("/admin/orgs/{org_id}/plan")
    async def admin_change_plan(request: Request, org_id: str, body: PlanChange) -> dict[str, Any]:
        state = _state(request)
        actor = await _require_admin(request, state)
        async with state.sessions() as session:
            version = await change_plan(
                session,
                state.redis,
                org_id=org_id,
                plan_name=body.plan,
                confirm_over_quota=body.confirm_over_quota,
                actor=actor,
                request_id=_request_id(request),
            )
        return {
            "org_id": org_id,
            "plan": version.plan_name,
            "plan_version": version.version,
            "effective": "now",
        }

    @app.post("/admin/orgs/{org_id}/unblock")
    async def admin_unblock(request: Request, org_id: str) -> dict[str, Any]:
        state = _state(request)
        actor = await _require_admin(request, state)
        async with state.sessions() as session:
            await unblock_org(
                session, state.redis, org_id=org_id, actor=actor, request_id=_request_id(request)
            )
        return {"org_id": org_id, "blocked": False}

    @app.get("/admin/orgs/{org_id}/abuse")
    async def admin_abuse(request: Request, org_id: str) -> dict[str, Any]:
        state = _state(request)
        await _require_admin(request, state)
        async with state.sessions() as session:
            await get_org(session, org_id)
            rows = await session.execute(
                select(AbuseEvent)
                .where(AbuseEvent.org_id == org_id)
                .order_by(AbuseEvent.at.desc())
                .limit(100)
            )
            events = [
                {
                    "at": _iso(r.at),
                    "kind": r.kind,
                    "strike": r.strike,
                    "blocked_until": _iso(r.blocked_until) if r.blocked_until else None,
                }
                for r in rows.scalars()
            ]
        strikes = await state.redis.hget(redis_keys.abuse(org_id), "strikes")
        return {"org_id": org_id, "current_strikes": int(strikes or 0), "events": events}

    # ------------------------------------------------------------ console: keys

    @app.post("/admin/keys", status_code=201)
    async def admin_create_key(request: Request, body: KeyCreate) -> dict[str, Any]:
        """Register a key. Creates the organisation first when org_name and plan are given."""
        state = _state(request)
        actor = await _require_admin(request, state)
        request_id = _request_id(request)
        signing = state.secrets.signing_pepper()
        async with state.sessions() as session:
            if body.org_id is not None:
                org_id = body.org_id
            elif body.org_name and body.plan:
                org = await create_org(
                    session,
                    state.redis,
                    name=body.org_name,
                    plan_name=body.plan,
                    actor=actor,
                    request_id=request_id,
                )
                org_id = org.id
            else:
                raise ApiError(422, "org_required", "Give org_id, or org_name and plan.")
            issued = await create_key(
                session,
                state.redis,
                signing,
                org_id=org_id,
                label=body.label,
                actor=actor,
                request_id=request_id,
                ttl_seconds=body.ttl_seconds if body.managed else None,
            )
        return {
            "key_id": issued.row.key_id,
            "api_key": issued.secret.raw,
            "org_id": issued.row.org_id,
            "label": issued.row.label,
            "state": issued.row.state,
            "managed": issued.row.managed,
            "expires_at": _iso(issued.row.expires_at) if issued.row.expires_at else None,
            "created_at": _iso(issued.row.created_at),
            "last4": issued.row.last4,
        }

    @app.get("/admin/keys")
    async def admin_list_keys(request: Request, org_id: str) -> dict[str, Any]:
        state = _state(request)
        await _require_admin(request, state)
        async with state.sessions() as session:
            rows = await session.execute(
                select(ApiKey).where(ApiKey.org_id == org_id).order_by(ApiKey.created_at)
            )
            keys = [
                {
                    "key_id": r.key_id,
                    "label": r.label,
                    "state": r.state,
                    "last4": r.last4,
                    "managed": r.managed,
                    "created_at": _iso(r.created_at),
                    "retire_at": _iso(r.retire_at) if r.retire_at else None,
                    "revoked_at": _iso(r.revoked_at) if r.revoked_at else None,
                }
                for r in rows.scalars()
            ]
        return {"org_id": org_id, "keys": keys}

    @app.post("/admin/keys/{key_id}/rotate", status_code=201)
    async def admin_rotate(request: Request, key_id: str) -> dict[str, Any]:
        state = _state(request)
        actor = await _require_admin(request, state)
        signing = state.secrets.signing_pepper()
        async with state.sessions() as session:
            issued = await rotate_key(
                session,
                state.redis,
                signing,
                key_id=key_id,
                actor=actor,
                request_id=_request_id(request),
                overlap_seconds=state.settings.key_overlap_seconds,
            )
            old = await session.get(ApiKey, key_id)
        return {
            "key_id": issued.row.key_id,
            "api_key": issued.secret.raw,
            "replaces": key_id,
            "old_key_retires_at": _iso(old.retire_at) if old and old.retire_at else None,
        }

    @app.post("/admin/keys/{key_id}/revoke")
    async def admin_revoke(request: Request, key_id: str, body: RevokeBody | None = None) -> dict[str, Any]:
        state = _state(request)
        actor = await _require_admin(request, state)
        scope = body.scope if body else "lineage"
        async with state.sessions() as session:
            revoked = await revoke_key(
                session, state.redis, key_id=key_id, scope=scope, actor=actor, request_id=_request_id(request)
            )
        return {"revoked": revoked, "scope": scope}

    @app.post("/v1/keys/rotate", status_code=201)
    async def self_rotate(request: Request) -> dict[str, Any]:
        """A key holder replaces its own active key. The old key keeps working through its overlap."""
        state = _state(request)
        parsed = _parse_api_key(request)
        adm, _ = await _admit(request, state, parsed, mode="verify", cost=0)
        auth = _auth_error(adm)
        if auth is not None:
            raise auth
        signing = state.secrets.signing_pepper()
        request_id = _request_id(request)
        async with state.sessions() as session:
            current = await session.get(ApiKey, parsed.key_id)
            if current is None:
                raise ApiError(401, "invalid_key", "The API key is not valid.")
            replacing = current.state == "retiring" and current.replacement_requested_at is not None
            if current.state != "active" and not replacing:
                raise ApiError(409, "key_not_active", "Only an active key can be rotated.")
            since = utcnow() - timedelta(hours=1)
            recent = await session.scalar(
                select(func.count())
                .select_from(ApiKey)
                .where(
                    ApiKey.lineage_id == current.lineage_id,
                    ApiKey.parent_key_id.is_not(None),
                    ApiKey.created_at >= since,
                )
            )
            limited = state.settings.dev_rotation_seconds == 0
            if limited and int(recent or 0) >= SELF_ROTATIONS_PER_LINEAGE_PER_HOUR:
                raise ApiError(
                    429,
                    "rotation_rate_limited",
                    "This key has been rotated too often this hour.",
                    headers={"Retry-After": "600"},
                    body={"retry_after_seconds": 600},
                )
            issued = await rotate_key(
                session,
                state.redis,
                signing,
                key_id=parsed.key_id,
                actor=f"key:{parsed.key_id}",
                request_id=request_id,
                overlap_seconds=state.settings.key_overlap_seconds,
            )
        return {
            "key_id": issued.row.key_id,
            "api_key": issued.secret.raw,
            "replaces": parsed.key_id,
            "expires_at": _iso(issued.row.expires_at) if issued.row.expires_at else None,
            "old_key_retires_at": _iso(utcnow() + timedelta(seconds=state.settings.key_overlap_seconds)),
        }

    # ------------------------------------------------------------ operator sign-in

    @app.post("/admin/login")
    async def admin_login(request: Request, body: LoginBody) -> JSONResponse:
        """Sign an operator in. Five wrong passwords lock the email for 15 minutes."""
        state = _state(request)
        _require_dashboard_header(request)
        email = _normalise_email(body.email)
        failures_key = f"op:fail:{email}"
        failures = int(await state.redis.get(failures_key) or 0)
        if failures >= LOGIN_FAILURES_ALLOWED:
            request.app.state.metrics.count_event("login_locked")
            raise ApiError(
                429,
                "login_locked",
                "Too many failed sign-ins. Try again later.",
                headers={"Retry-After": str(LOGIN_LOCK_SECONDS)},
                body={"retry_after_seconds": LOGIN_LOCK_SECONDS},
            )
        async with state.sessions() as session:
            operator = await session.scalar(
                select(Operator).where(Operator.email == email, Operator.disabled.is_(False))
            )
        # Always run one password check, so a missing account takes as long as a wrong password.
        stored = operator.password_hash if operator is not None else DUMMY_PASSWORD_HASH
        matched = verify_password(body.password, stored)
        if operator is None or not matched:
            request.app.state.metrics.count_event("login_failed")
            await state.redis.incr(failures_key)
            await state.redis.expire(failures_key, LOGIN_LOCK_SECONDS)
            raise ApiError(401, "invalid_login", "The email or password is not right.")
        await state.redis.delete(failures_key)
        request.app.state.metrics.count_event("login_succeeded")
        token = secrets.token_urlsafe(32)
        await state.redis.set(_session_key(token), email, ex=SESSION_SECONDS)
        response = JSONResponse({"email": email, "expires_in_seconds": SESSION_SECONDS})
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=state.settings.cookie_secure,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/admin/logout")
    async def admin_logout(request: Request) -> JSONResponse:
        state = _state(request)
        _require_dashboard_header(request)
        token = request.cookies.get(SESSION_COOKIE, "")
        if token:
            await state.redis.delete(_session_key(token))
        response = JSONResponse({"signed_out": True})
        response.delete_cookie(SESSION_COOKIE, path="/")
        return response

    @app.get("/admin/session")
    async def admin_session(request: Request) -> dict[str, Any]:
        state = _state(request)
        token = request.cookies.get(SESSION_COOKIE, "")
        raw = await state.redis.get(_session_key(token)) if token else None
        if raw is None:
            raise ApiError(401, "not_signed_in", "Sign in to the dashboard.")
        return {"email": _text(raw), "expires_in_seconds": SESSION_SECONDS}

    @app.post("/admin/operators", status_code=201)
    async def admin_create_operator(request: Request, body: OperatorCreate) -> dict[str, Any]:
        """Create an operator who can sign in. Without a password, one is generated and shown once."""
        state = _state(request)
        actor = await _require_admin(request, state)
        email = _normalise_email(body.email)
        generated = body.password is None
        password = body.password or secrets.token_urlsafe(18)
        row = Operator(id=f"op_{secrets.token_hex(6)}", email=email, password_hash=hash_password(password))
        async with state.sessions() as session:
            session.add(row)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                raise ApiError(
                    409, "operator_exists", "An operator with this email already exists."
                ) from None
        result: dict[str, Any] = {"id": row.id, "email": email, "created_by": actor}
        if generated:
            result["password"] = password
        return result

    # ------------------------------------------------------------ developer accounts

    async def _require_developer(request: Request, state: AppState, *, write: bool) -> tuple[str, str]:
        """Return (developer id, organisation id) for the signed-in developer. Developers see nothing else."""
        token = request.cookies.get(DEV_SESSION_COOKIE, "")
        raw = await state.redis.get(_dev_session_key(token)) if token else None
        if raw is None:
            raise ApiError(401, "not_signed_in", "Sign in to your developer account.")
        if write:
            _require_dashboard_header(request)
        developer_id = _text(raw)
        async with state.sessions() as session:
            row = await session.get(Developer, developer_id)
            if row is None or row.disabled:
                raise ApiError(401, "not_signed_in", "Sign in to your developer account.")
            return row.id, row.org_id

    async def _open_developer_session(
        state: AppState, developer_id: str, email: str, org_id: str, status_code: int = 200
    ) -> JSONResponse:
        token = secrets.token_urlsafe(32)
        await state.redis.set(_dev_session_key(token), developer_id, ex=SESSION_SECONDS)
        body = {"email": email, "org_id": org_id, "expires_in_seconds": SESSION_SECONDS}
        response = JSONResponse(body, status_code=status_code)
        response.set_cookie(
            DEV_SESSION_COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=state.settings.cookie_secure,
            samesite="strict",
            path="/",
        )
        return response

    @app.post("/dev/signup", status_code=201)
    async def developer_signup(request: Request, body: DeveloperSignup) -> JSONResponse:
        """Create an organisation on the free plan and a developer account that owns it."""
        state = _state(request)
        _require_dashboard_header(request)
        email = _normalise_email(body.email)
        async with state.sessions() as session:
            taken = await session.scalar(select(Developer.id).where(Developer.email == email))
            if taken is not None:
                raise ApiError(
                    409, "email_taken", "An account with this email already exists. Sign in instead."
                )
            org = await create_org(
                session,
                state.redis,
                name=body.company.strip(),
                plan_name="free",
                actor=f"signup:{email}",
                request_id=_request_id(request),
            )
            row = Developer(
                id=f"dev_{secrets.token_hex(6)}",
                email=email,
                password_hash=hash_password(body.password),
                org_id=org.id,
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                raise ApiError(
                    409, "email_taken", "An account with this email already exists. Sign in instead."
                ) from None
        request.app.state.metrics.count_event("developer_signup")
        return await _open_developer_session(state, row.id, email, org.id, status_code=201)

    @app.post("/dev/login")
    async def developer_login(request: Request, body: DeveloperLogin) -> JSONResponse:
        state = _state(request)
        _require_dashboard_header(request)
        email = _normalise_email(body.email)
        failures_key = f"dev:fail:{email}"
        failures = int(await state.redis.get(failures_key) or 0)
        if failures >= LOGIN_FAILURES_ALLOWED:
            request.app.state.metrics.count_event("developer_login_locked")
            raise ApiError(
                429,
                "login_locked",
                "Too many failed sign-ins. Try again later.",
                headers={"Retry-After": str(LOGIN_LOCK_SECONDS)},
                body={"retry_after_seconds": LOGIN_LOCK_SECONDS},
            )
        async with state.sessions() as session:
            row = await session.scalar(
                select(Developer).where(Developer.email == email, Developer.disabled.is_(False))
            )
        stored = row.password_hash if row is not None else DUMMY_PASSWORD_HASH
        matched = verify_password(body.password, stored)
        if row is None or not matched:
            request.app.state.metrics.count_event("developer_login_failed")
            await state.redis.incr(failures_key)
            await state.redis.expire(failures_key, LOGIN_LOCK_SECONDS)
            raise ApiError(401, "invalid_login", "The email or password is not right.")
        await state.redis.delete(failures_key)
        request.app.state.metrics.count_event("developer_login_succeeded")
        return await _open_developer_session(state, row.id, email, row.org_id)

    @app.post("/dev/logout")
    async def developer_logout(request: Request) -> JSONResponse:
        state = _state(request)
        _require_dashboard_header(request)
        token = request.cookies.get(DEV_SESSION_COOKIE, "")
        if token:
            await state.redis.delete(_dev_session_key(token))
        response = JSONResponse({"signed_out": True})
        response.delete_cookie(DEV_SESSION_COOKIE, path="/")
        return response

    @app.get("/dev/session")
    async def developer_session(request: Request) -> dict[str, Any]:
        state = _state(request)
        developer_id, org_id = await _require_developer(request, state, write=False)
        async with state.sessions() as session:
            row = await session.get(Developer, developer_id)
            org = await get_org(session, org_id)
        return {"email": row.email if row else "", "org_id": org_id, "company": org.name}

    @app.get("/dev/account")
    async def developer_account(request: Request) -> dict[str, Any]:
        """The developer's own organisation: plan, allowance used, amount, and every key with its expiry."""
        state = _state(request)
        _, org_id = await _require_developer(request, state, write=False)
        now = utcnow()
        period = period_of(now)
        period_start, period_end = period_bounds(period)
        async with state.sessions() as session:
            org = await get_org(session, org_id)
            version = await session.get(PlanVersion, org.plan_version_id)
            if version is None:
                raise not_found("The plan")
            used, amount = await period_usage(session, org_id, period)
            keys = list(
                (
                    await session.execute(
                        select(ApiKey).where(ApiKey.org_id == org_id).order_by(ApiKey.created_at)
                    )
                )
                .scalars()
                .all()
            )
        return {
            "company": org.name,
            "plan": {
                "name": version.plan_name,
                "monthly_quota": version.monthly_quota,
                "price_per_call_paise": version.price_per_call_paise,
                "rate_per_sec": version.rate_per_sec,
            },
            "usage": {
                "used": used,
                "remaining": max(0, version.monthly_quota - used),
                "amount_paise": amount,
                "currency": "INR",
                "resets_at": _iso(period_end),
                "period_start": _iso(period_start),
            },
            "keys": [_key_view(key, now) for key in keys],
            "live_key_limit": MAX_LIVE_KEYS_PER_ORG,
            "as_of": _iso(now),
        }

    @app.post("/dev/keys", status_code=201)
    async def developer_create_key(request: Request, body: DeveloperKey) -> dict[str, Any]:
        state = _state(request)
        developer_id, org_id = await _require_developer(request, state, write=True)
        if body.ttl_seconds not in ALLOWED_KEY_TTLS:
            raise ApiError(422, "invalid_ttl", "Choose 60 minutes, 1 day, 30 days, or no expiry.")
        async with state.sessions() as session:
            issued = await create_key(
                session,
                state.redis,
                state.secrets.signing_pepper(),
                org_id=org_id,
                label=body.label,
                actor=f"developer:{developer_id}",
                request_id=_request_id(request),
                ttl_seconds=body.ttl_seconds,
            )
        return {
            "key_id": issued.row.key_id,
            "api_key": issued.secret.raw,
            "label": issued.row.label,
            "expires_at": _iso(issued.row.expires_at) if issued.row.expires_at else None,
        }

    @app.post("/dev/keys/{key_id}/revoke")
    async def developer_revoke_key(request: Request, key_id: str) -> dict[str, Any]:
        state = _state(request)
        developer_id, org_id = await _require_developer(request, state, write=True)
        async with state.sessions() as session:
            key = await session.get(ApiKey, key_id)
            if key is None or key.org_id != org_id:
                raise not_found("The key")
            await revoke_key(
                session,
                state.redis,
                key_id=key_id,
                scope="key",
                actor=f"developer:{developer_id}",
                request_id=_request_id(request),
            )
        return {"key_id": key_id, "action": "revoked"}

    @app.post("/admin/developers", status_code=201)
    async def admin_create_developer(request: Request, body: DeveloperCreate) -> dict[str, Any]:
        """Create a developer account for an existing organisation.

        Without a password, one is generated and shown once.
        """
        state = _state(request)
        actor = await _require_admin(request, state)
        email = _normalise_email(body.email)
        generated = body.password is None
        password = body.password or secrets.token_urlsafe(18)
        async with state.sessions() as session:
            await get_org(session, body.org_id)
            row = Developer(
                id=f"dev_{secrets.token_hex(6)}",
                email=email,
                password_hash=hash_password(password),
                org_id=body.org_id,
            )
            session.add(row)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                raise ApiError(409, "email_taken", "An account with this email already exists.") from None
        result: dict[str, Any] = {"id": row.id, "email": email, "org_id": body.org_id, "created_by": actor}
        if generated:
            result["password"] = password
        return result

    # ------------------------------------------------------------ operator dashboard

    @app.get("/admin/dashboard")
    async def dashboard_page() -> Response:
        return Response(
            _static("dashboard.html"), media_type="text/html; charset=utf-8", headers=DASHBOARD_HEADERS
        )

    @app.get("/dev")
    async def developer_page() -> Response:
        return Response(_static("dev.html"), media_type="text/html; charset=utf-8", headers=DASHBOARD_HEADERS)

    @app.get("/dev/app.js")
    async def developer_script() -> Response:
        return Response(
            _static("dev.js"), media_type="text/javascript; charset=utf-8", headers=DASHBOARD_HEADERS
        )

    @app.get("/admin/dashboard/app.css")
    async def dashboard_stylesheet() -> Response:
        return Response(_static("app.css"), media_type="text/css; charset=utf-8", headers=DASHBOARD_HEADERS)

    @app.get("/admin/dashboard/app.js")
    async def dashboard_script() -> Response:
        return Response(
            _static("dashboard.js"), media_type="text/javascript; charset=utf-8", headers=DASHBOARD_HEADERS
        )

    @app.get("/admin/dashboard/summary")
    async def dashboard_summary(request: Request) -> dict[str, Any]:
        state = _state(request)
        await _require_admin(request, state)
        now = utcnow()
        period = period_of(now)
        soon = now + timedelta(minutes=60)
        async with state.sessions() as session:
            organisations = await session.scalar(select(func.count()).select_from(Organization))
            rows = await session.execute(select(ApiKey.state, func.count()).group_by(ApiKey.state))
            by_state = {name: int(count) for name, count in rows.all()}
            expiring = await session.scalar(
                select(func.count())
                .select_from(ApiKey)
                .where(
                    ApiKey.state.in_(["active", "retiring"]),
                    ApiKey.expires_at.is_not(None),
                    ApiKey.expires_at > now,
                    ApiKey.expires_at <= soon,
                )
            )
            replacing = await session.scalar(
                select(func.count())
                .select_from(ApiKey)
                .where(ApiKey.state == "retiring", ApiKey.replacement_requested_at.is_not(None))
            )
            calls, amount = (
                await session.execute(
                    select(
                        func.coalesce(func.sum(UsageEvent.cost), 0),
                        func.coalesce(func.sum(UsageEvent.amount_paise), 0),
                    ).where(UsageEvent.period == period, UsageEvent.status == "served")
                )
            ).one()
        live = by_state.get("active", 0) + by_state.get("retiring", 0)
        return {
            "organisations": int(organisations or 0),
            "keys_live": live,
            "keys_active": by_state.get("active", 0),
            "keys_retiring": by_state.get("retiring", 0),
            "keys_revoked": by_state.get("revoked", 0),
            "keys_replacing": int(replacing or 0),
            "keys_expiring_within_hour": int(expiring or 0),
            "calls_this_period": int(calls),
            "amount_paise_this_period": int(amount),
            "period": f"{period // 100:04d}-{period % 100:02d}",
            "as_of": _iso(now),
        }

    @app.get("/admin/dashboard/customers")
    async def dashboard_customers(
        request: Request,
        limit: int = Query(default=25, ge=1, le=100),
        offset: int = Query(default=0, ge=0, le=1000000),
        search: str = Query(default="", max_length=80),
    ) -> dict[str, Any]:
        """One page of customers, newest first, optionally filtered by name."""
        state = _state(request)
        await _require_admin(request, state)
        now = utcnow()
        period = period_of(now)
        term = search.strip()
        async with state.sessions() as session:
            matching = select(Organization)
            if term:
                matching = matching.where(Organization.name.ilike(f"%{_escape_like(term)}%", escape="\\"))
            total = await session.scalar(select(func.count()).select_from(matching.subquery()))
            orgs = list(
                (
                    await session.execute(
                        matching.order_by(Organization.created_at.desc(), Organization.id)
                        .offset(offset)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
            org_ids = [org.id for org in orgs]
            keys = list(
                (
                    await session.execute(
                        select(ApiKey).where(ApiKey.org_id.in_(org_ids)).order_by(ApiKey.created_at)
                    )
                )
                .scalars()
                .all()
            )
            versions = {
                version.id: version
                for version in (
                    await session.execute(
                        select(PlanVersion).where(PlanVersion.id.in_([org.plan_version_id for org in orgs]))
                    )
                ).scalars()
            }
            usage_rows = await session.execute(
                select(UsageEvent.org_id, func.sum(UsageEvent.cost), func.sum(UsageEvent.amount_paise))
                .where(
                    UsageEvent.period == period, UsageEvent.status == "served", UsageEvent.org_id.in_(org_ids)
                )
                .group_by(UsageEvent.org_id)
            )
            usage = {org_id: (int(calls), int(amount)) for org_id, calls, amount in usage_rows.all()}
        keys_by_org: dict[str, list[ApiKey]] = {}
        for key in keys:
            keys_by_org.setdefault(key.org_id, []).append(key)
        customers: list[dict[str, Any]] = []
        for org in orgs:
            org_keys = keys_by_org.get(org.id, [])
            calls, amount = usage.get(org.id, (0, 0))
            version = versions.get(org.plan_version_id)
            customers.append(
                {
                    "id": org.id,
                    "name": org.name,
                    "plan": version.plan_name if version else None,
                    "created_at": _iso(org.created_at),
                    "keys_total": len(org_keys),
                    "keys_live": sum(1 for key in org_keys if key.state != "revoked"),
                    "calls_this_period": calls,
                    "amount_paise_this_period": amount,
                    "keys": [_key_view(key, now) for key in org_keys],
                }
            )
        return {
            "customers": customers,
            "total": int(total or 0),
            "offset": offset,
            "limit": limit,
            "as_of": _iso(now),
        }

    @app.post("/admin/keys/{key_id}/delete")
    async def admin_delete_key(request: Request, key_id: str, body: DeleteBody) -> dict[str, Any]:
        """Delete a key. With replace, the key keeps working for the overlap while the holder's client creates
        a new key itself. Without it, the key stops at once."""
        state = _state(request)
        actor = await _require_admin(request, state)
        request_id = _request_id(request)
        async with state.sessions() as session:
            if body.replace:
                key = await request_replacement(
                    session,
                    state.redis,
                    key_id=key_id,
                    overlap_seconds=body.overlap_seconds,
                    actor=actor,
                    request_id=request_id,
                )
                return {
                    "key_id": key_id,
                    "action": "replacement_requested",
                    "state": key.state,
                    "old_key_retires_at": _iso(key.retire_at) if key.retire_at else None,
                    "note": "The holder's client creates the replacement key the next time it calls the API.",
                }
            revoked = await revoke_key(
                session, state.redis, key_id=key_id, scope="key", actor=actor, request_id=request_id
            )
        return {"key_id": key_id, "action": "revoked", "revoked": revoked}

    return app
