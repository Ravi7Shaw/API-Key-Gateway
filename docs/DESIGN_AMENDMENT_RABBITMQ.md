# Design amendment: usage events through RabbitMQ

Status: approved by the project owner. Amends decision D-10 in the design (version 1.1).

## Decision

D-10 said that no response is sent until the usage ledger row is committed to PostgreSQL. With the
RabbitMQ transport, that rule becomes:

> No response is sent until RabbitMQ has confirmed that the usage event is stored on disk. A consumer in each
> API process then writes the event to the ledger.

The direct transport, where the ledger row is committed before the response, remains the default.

## Why

The broker takes the writes out of the request path, so a burst of billed calls is queued instead of
competing for database connections. Admission is still decided in Redis, so the rate and allowance limits
are not affected.

## How it works

- The route publishes a persistent message to the durable quorum queue `usage.served`, with publisher
  confirms on. The route waits for the confirmation.
- The consumer acknowledges a message only after the ledger commit. A duplicate (the same request id, unique
  key 23505) is acknowledged without a second row. A message that breaks any other constraint, or cannot be
  read, goes to the dead-letter queue `usage.failed`. Any other failure is requeued.
- If the broker is not connected, the route refuses the call with 503 `ledger_unavailable`, refunds the
  admission, and charges nothing.

## Failure cases, stated plainly

- **Confirmation lost after the broker stored the event.** The route refunds the call and answers 503. The
  consumer still bills it. One unanswered call can therefore be billed. The usage view shows it. Fixing this
  fully needs a reconciliation job, which is not built.
- **Consumer offline.** Events wait in the durable queue. Usage in the dashboard lags until the consumer
  returns. Quota enforcement in Redis is unaffected.
- **Unknown company or other constraint.** The event goes to `usage.failed`. Nothing is billed for it, and an
  operator must read and resolve it.
- **Broker restarts with messages in flight.** Quorum queues keep confirmed messages on disk.

## Enabling it

- Locally: `QUOTES_USAGE_TRANSPORT=rabbitmq`, and `QUOTES_RABBITMQ_URL` if the broker is not on
  `amqp://guest:guest@127.0.0.1:5672/%2F`.
- On AWS: `USAGE_TRANSPORT=rabbitmq ./deploy.sh`. The broker runs on the data node, inside the VPC only.

## Not covered by this amendment

- Real HashiCorp Vault, which is still the development stub on AWS.
- A separate worker fleet. The consumer runs inside each API process.
- Readiness checks for the broker.
