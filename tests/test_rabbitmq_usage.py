"""The RabbitMQ usage transport, against a real broker (design D-10, as amended).

Needs a running broker. Start one with:
    docker run -d --name rmq -p 5672:5672 -p 15672:15672 rabbitmq:3-management
The tests read QUOTES_TEST_RABBITMQ_URL, which defaults to the guest account on localhost.
Without a broker the tests are skipped, and the reason is printed in the summary.
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from urllib.parse import urlparse

import aio_pika
import httpx
import pytest
from conftest import TEST_DB_URL, TEST_REDIS_URL, Cluster, new_org
from redis.asyncio import Redis
from sqlalchemy import func, select

from quotes_api.db import SessionProvider, make_engine
from quotes_api.models import UsageEvent
from quotes_api.service import latest_plan_version, period_of
from quotes_api.usage_queue import DEAD_LETTER_QUEUE, QUEUE, ServedCall, UsageQueue, UsageQueueError

RABBIT_URL = os.environ.get("QUOTES_TEST_RABBITMQ_URL", "amqp://guest:guest@127.0.0.1:5672/%2F")


def _broker_reachable() -> bool:
    parsed = urlparse(RABBIT_URL)
    try:
        with socket.create_connection((parsed.hostname or "127.0.0.1", parsed.port or 5672), timeout=2):
            return True
    except OSError:
        return False


pytestmark = pytest.mark.skipif(
    not _broker_reachable(),
    reason="no RabbitMQ broker at QUOTES_TEST_RABBITMQ_URL (start one with docker, see this file's header)",
)


def _call(org_id: str, plan_version_id: int, request_id: str | None = None) -> ServedCall:
    return ServedCall(
        request_id=request_id or f"req_{uuid.uuid4().hex}",
        org_id=org_id,
        key_id=uuid.uuid4().hex[:12],
        admitted_at=datetime.now(UTC).isoformat(),
        period=period_of(datetime.now(UTC)),
        route="GET /v1/quote",
        cost=1,
        unit_price_paise=50,
        plan_version_id=plan_version_id,
        idempotency_key=None,
    )


async def _wait_for(predicate: Callable[[], Awaitable[bool]], seconds: float = 20.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.2)
    raise AssertionError("the condition did not become true in time")


async def _ledger_count(sessions: SessionProvider, request_id: str) -> int:
    async with sessions() as session:
        return int(
            await session.scalar(
                select(func.count()).select_from(UsageEvent).where(UsageEvent.request_id == request_id)
            )
            or 0
        )


def test_a_publish_returns_only_after_the_broker_confirms_and_the_event_is_queued(cluster: Cluster) -> None:
    del cluster

    async def run() -> str:
        queue = UsageQueue(RABBIT_URL)
        connection = await aio_pika.connect_robust(RABBIT_URL, timeout=10)
        channel = await connection.channel()
        await channel.declare_queue(DEAD_LETTER_QUEUE, durable=True)
        await channel.declare_queue(
            QUEUE,
            durable=True,
            arguments={
                "x-queue-type": "quorum",
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": DEAD_LETTER_QUEUE,
            },
        )
        await channel.close()
        await connection.close()
        await queue._connect()  # the test drives the connection directly; it is private on purpose
        request_id = f"req_{uuid.uuid4().hex}"
        await queue.publish(_call("org_probe", 1, request_id))
        # Take the probe back out, so no other test's worker consumes it.
        taken = await channel_for_cleanup(RABBIT_URL, request_id)
        await queue.close()
        assert taken
        return request_id

    request_id = asyncio.run(run())
    assert request_id.startswith("req_")


def test_the_worker_writes_each_event_once_even_when_it_is_delivered_twice(
    cluster: Cluster, admin: httpx.Client
) -> None:
    org = new_org(admin, "pro", f"Broker org {uuid.uuid4().hex[:6]}")
    request_id = f"req_{uuid.uuid4().hex}"

    async def run() -> int:
        sessions = SessionProvider()
        await sessions.install(make_engine(TEST_DB_URL))
        redis = Redis.from_url(TEST_REDIS_URL)
        async with sessions() as session:
            version = await latest_plan_version(session, "pro")
        queue = UsageQueue(RABBIT_URL)
        worker = asyncio.create_task(queue.run(sessions, redis))
        await _wait_for(lambda: _connected(queue))
        event = _call(org, version.id, request_id)
        await queue.publish(event)
        await queue.publish(event)  # the same event twice, as after a lost confirmation
        await _wait_for(lambda: _is_recorded(sessions, request_id))
        await asyncio.sleep(1.0)
        count = await _ledger_count(sessions, request_id)
        worker.cancel()
        await queue.close()
        await redis.aclose()
        await sessions.close()
        return count

    assert asyncio.run(run()) == 1, "a duplicate delivery must never create a second ledger row"


def test_an_unreadable_event_is_moved_to_the_dead_letter_queue(cluster: Cluster) -> None:
    del cluster

    async def run() -> bool:
        sessions = SessionProvider()
        await sessions.install(make_engine(TEST_DB_URL))
        redis = Redis.from_url(TEST_REDIS_URL)
        queue = UsageQueue(RABBIT_URL)
        worker = asyncio.create_task(queue.run(sessions, redis))
        await _wait_for(lambda: _connected(queue))
        connection = await aio_pika.connect_robust(RABBIT_URL, timeout=10)
        channel = await connection.channel(publisher_confirms=True)
        marker = f"not-json-{uuid.uuid4().hex}"
        await channel.default_exchange.publish(
            aio_pika.Message(body=marker.encode(), message_id="bad-1"), routing_key=QUEUE, mandatory=True
        )
        dead = await channel.declare_queue(DEAD_LETTER_QUEUE, durable=True)
        found = False
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and not found:
            message = await dead.get(fail=False)
            if message is not None:
                found = message.body.decode() == marker
                await message.ack()
            else:
                await asyncio.sleep(0.2)
        worker.cancel()
        await queue.close()
        await connection.close()
        await redis.aclose()
        await sessions.close()
        return found

    assert asyncio.run(run()), "the unreadable event must reach the dead-letter queue, not vanish"


def test_publishing_without_a_broker_is_refused_not_silently_dropped(cluster: Cluster) -> None:
    del cluster

    async def run() -> None:
        queue = UsageQueue("amqp://guest:guest@127.0.0.1:1/%2F")
        with pytest.raises(UsageQueueError):
            await queue.publish(_call("org_none", 1))

    asyncio.run(run())


async def channel_for_cleanup(url: str, request_id: str) -> bool:
    """Remove the probe event this test published from the queue, and report whether it was there."""
    connection = await aio_pika.connect_robust(url, timeout=10)
    channel = await connection.channel()
    # passive: only check that the queue exists. Redeclaring it with other settings is refused by the broker.
    queue = await channel.declare_queue(QUEUE, passive=True)
    found = False
    for _ in range(50):
        message = await queue.get(fail=False)
        if message is None:
            break
        if message.message_id == request_id:
            found = True
        await message.ack()
        if found:
            break
    await connection.close()
    return found


async def _connected(queue: UsageQueue) -> bool:
    return bool(queue.connected)


async def _is_recorded(sessions: SessionProvider, request_id: str) -> bool:
    return bool(await _ledger_count(sessions, request_id) >= 1)


def test_the_event_payload_round_trips_through_json_without_loss() -> None:
    call = _call("org_x", 2)
    decoded = ServedCall(**json.loads(json.dumps(call.__dict__)))
    assert decoded == call
