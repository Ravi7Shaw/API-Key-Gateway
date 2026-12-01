"""RabbitMQ transport for served-call usage (design D-10, as amended).

With this transport, a customer's answer waits until the broker confirms that the usage
event is stored on disk. A consumer in each API process then writes confirmed events to
the ledger. A duplicate event is skipped, so a redelivery never bills twice. An event that
cannot be read moves to a dead-letter queue, where an operator can read it.

Known limit: if the broker stores an event but the confirmation is lost, the route refunds
the call and answers 503, while the consumer still bills that call. One unanswered call
can therefore be billed. The usage view shows it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import datetime

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage, AbstractQueue, AbstractRobustConnection
from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError

from quotes_api.db import SessionProvider
from quotes_api.service import record_usage

QUEUE = "usage.served"
DEAD_LETTER_QUEUE = "usage.failed"
PREFETCH = 200
UNIQUE_VIOLATION = "23505"
RECONNECT_MAX_SECONDS = 30.0
LOG = logging.getLogger("quotes_api.usage")


class UsageQueueError(Exception):
    """The broker is not connected, so the usage event cannot be confirmed."""


@dataclass(frozen=True)
class ServedCall:
    request_id: str
    org_id: str
    key_id: str
    admitted_at: str
    period: int
    route: str
    cost: int
    unit_price_paise: int
    plan_version_id: int
    idempotency_key: str | None


class UsageQueue:
    def __init__(self, url: str) -> None:
        self._url = url
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractChannel | None = None
        self._queue: AbstractQueue | None = None
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    async def _connect(self) -> None:
        connection = await aio_pika.connect_robust(self._url, timeout=10)
        channel = await connection.channel(publisher_confirms=True)
        await channel.set_qos(prefetch_count=PREFETCH)
        await channel.declare_queue(DEAD_LETTER_QUEUE, durable=True)
        queue = await channel.declare_queue(
            QUEUE,
            durable=True,
            arguments={
                "x-queue-type": "quorum",
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": DEAD_LETTER_QUEUE,
            },
        )
        self._connection, self._channel, self._queue = connection, channel, queue
        self._connected = True

    async def publish(self, call: ServedCall) -> None:
        """Returns only after the broker has confirmed the event is stored on disk."""
        channel = self._channel
        if not self._connected or channel is None:
            raise UsageQueueError("the usage queue is not connected")
        message = aio_pika.Message(
            body=json.dumps(asdict(call)).encode("utf-8"),
            content_type="application/json",
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            message_id=call.request_id,
        )
        await channel.default_exchange.publish(message, routing_key=QUEUE, mandatory=True)

    async def run(self, sessions: SessionProvider, redis: Redis) -> None:
        """Keep a consumer running. Reconnects with a growing pause, up to 30 seconds."""
        delay = 1.0
        while True:
            try:
                await self._connect()
                delay = 1.0
                await self._consume(sessions, redis)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.warning("usage queue connection lost: %s", type(exc).__name__)
            self._connected = False
            await asyncio.sleep(delay)
            delay = min(delay * 2, RECONNECT_MAX_SECONDS)

    async def _consume(self, sessions: SessionProvider, redis: Redis) -> None:
        queue = self._queue
        if queue is None:
            raise UsageQueueError("the usage queue is not declared")
        async with queue.iterator() as messages:
            async for message in messages:
                await settle(message, sessions, redis)

    async def close(self) -> None:
        self._connected = False
        if self._connection is not None:
            await self._connection.close()


async def settle(message: AbstractIncomingMessage, sessions: SessionProvider, redis: Redis) -> None:
    """Write one confirmed event to the ledger, then acknowledge it.

    Acknowledged only after the ledger commit. A duplicate is acknowledged without a second
    row. A failed write is requeued. An unreadable event goes to the dead-letter queue.
    """
    try:
        call = ServedCall(**json.loads(message.body))
        admitted = datetime.fromisoformat(call.admitted_at)
    except (ValueError, TypeError):
        LOG.error("unreadable usage event %s moved to %s", message.message_id, DEAD_LETTER_QUEUE)
        await message.reject(requeue=False)
        return
    try:
        await record_usage(
            sessions,
            redis,
            request_id=call.request_id,
            org_id=call.org_id,
            key_id=call.key_id,
            admitted_at=admitted,
            period=call.period,
            route=call.route,
            cost=call.cost,
            unit_price_paise=call.unit_price_paise,
            plan_version_id=call.plan_version_id,
            idempotency_key=call.idempotency_key,
        )
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) == UNIQUE_VIOLATION:
            LOG.info("usage event %s was already recorded; skipped", call.request_id)
            await message.ack()
            return
        # Any other constraint, such as an unknown company, is a bad event, not a duplicate.
        LOG.error(
            "usage event %s violates a constraint and is moved to %s", call.request_id, DEAD_LETTER_QUEUE
        )
        await message.reject(requeue=False)
        return
    except Exception:
        LOG.exception("usage event %s not recorded yet; it will be retried", call.request_id)
        await message.nack(requeue=True)
        return
    await message.ack()
