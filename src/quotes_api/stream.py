"""Usage updates over WebSocket (design 6.6, D-27, 13.4).

A push is sent only after the ledger commit, at most once per org per interval. Messages are hints:
clients that reconnect or see a gap read GET /usage, which is the truth.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from quotes_api import redis_keys
from quotes_api.db import SessionProvider
from quotes_api.service import period_of, period_usage, utcnow

log = logging.getLogger("quotes_api.stream")
SUBPROTOCOL = "quotes.v1"
REVOCATION_CHECK_SECONDS = 25.0
RECONCILE_SECONDS = 60.0
COUNTER_TTL_SECONDS = 40 * 86400

router = APIRouter()


def ticket_digest(ticket: str) -> str:
    return hashlib.sha256(ticket.encode("ascii")).hexdigest()


class UsagePusher:
    """Coalesces pushes per org: at most one message per interval, sent after the commit it reports.

    Reads the served counter, not the ledger, so a push costs the same at any ledger size. The counter is
    re-derived from the ledger every RECONCILE_SECONDS per org, which bounds any drift.
    """

    def __init__(self, redis: Redis, sessions: SessionProvider, interval: float) -> None:
        self._redis = redis
        self._sessions = sessions
        self._interval = interval
        self._pending: set[str] = set()
        self._reconciled_at: dict[str, float] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def schedule(self, org_id: str) -> None:
        if org_id in self._pending:
            return
        self._pending.add(org_id)
        task = asyncio.create_task(self._flush_later(org_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _flush_later(self, org_id: str) -> None:
        await asyncio.sleep(self._interval)
        self._pending.discard(org_id)
        try:
            await self.publish_usage(org_id)
        except Exception:
            log.exception("usage push failed for %s", org_id)

    async def _counter(self, org_id: str, period: int) -> tuple[int, int]:
        loop = asyncio.get_running_loop()
        key = redis_keys.served(org_id, period)
        last = self._reconciled_at.get(org_id, 0.0)
        if loop.time() - last >= RECONCILE_SECONDS or not await self._redis.exists(key):
            async with self._sessions() as session:
                used, amount = await period_usage(session, org_id, period)
            async with self._redis.pipeline(transaction=True) as pipe:
                pipe.hset(key, mapping={"calls": used, "amount_paise": amount})
                pipe.expire(key, COUNTER_TTL_SECONDS)
                await pipe.execute()
            self._reconciled_at[org_id] = loop.time()
            return used, amount
        values = await self._redis.hmget(key, "calls", "amount_paise")
        return int(values[0] or 0), int(values[1] or 0)

    async def publish_usage(self, org_id: str) -> None:
        period = period_of(utcnow())
        used, amount = await self._counter(org_id, period)
        quota_raw = await self._redis.hget(redis_keys.org_plan(org_id), "quota")
        quota = int(quota_raw) if quota_raw is not None else 0
        await publish_event(
            self._redis,
            org_id,
            "usage.updated",
            {
                "used": used,
                "remaining": max(0, quota - used),
                "amount_paise": amount,
                "period": f"{period // 100:04d}-{period % 100:02d}",
                "as_of": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        )

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


async def publish_event(redis: Redis, org_id: str, kind: str, body: dict[str, Any]) -> None:
    seq = await redis.incr(redis_keys.sequence(org_id))
    message = {"type": kind, "seq": int(seq), "org_id": org_id, **body}
    await redis.publish(redis_keys.channel(org_id), json.dumps(message))


def _ticket_from_protocols(header: str) -> str | None:
    for raw_item in header.split(","):
        item = raw_item.strip()
        if item.startswith("ticket."):
            return item[len("ticket.") :]
    return None


@router.websocket("/v1/usage/stream")
async def usage_stream(websocket: WebSocket) -> None:
    state = websocket.app.state.quotes
    redis: Redis = state.redis
    ticket = _ticket_from_protocols(websocket.headers.get("sec-websocket-protocol", ""))
    if ticket is None:
        await websocket.close(code=1008)
        return
    raw = await redis.getdel(redis_keys.ticket(ticket_digest(ticket)))
    if raw is None:
        await websocket.close(code=1008)
        return
    claim = json.loads(raw)
    org_id: str = claim["org"]
    key_id: str = claim["key_id"]
    await websocket.accept(subprotocol=SUBPROTOCOL)

    pubsub = redis.pubsub()
    await pubsub.subscribe(redis_keys.channel(org_id))
    closed = asyncio.Event()

    async def watch_client() -> None:
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                closed.set()
                return

    watcher = asyncio.create_task(watch_client())
    loop = asyncio.get_running_loop()
    next_check = loop.time() + REVOCATION_CHECK_SECONDS
    try:
        while not closed.is_set():
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message is not None and message.get("type") == "message":
                await websocket.send_text(str(message["data"]))
            if key_id != "admin" and loop.time() >= next_check:
                next_check = loop.time() + REVOCATION_CHECK_SECONDS
                state_now = await redis.hget(redis_keys.key_record(key_id), "state")
                if state_now == "revoked":
                    await websocket.close(code=1008, reason="key_revoked")
                    break
    except WebSocketDisconnect:
        pass
    finally:
        watcher.cancel()
        await pubsub.unsubscribe(redis_keys.channel(org_id))
        await pubsub.aclose()


def ticket_claim(org_id: str, key_id: str) -> str:
    return json.dumps({"org": org_id, "key_id": key_id, "issued": datetime.now(UTC).isoformat()})
