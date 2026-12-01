# Limitations

This file says what the package does not do, and how it can still fail. Each item is either a known gap or
something that was not verified.

## Stand-ins and unverified parts

- **Vault is a stand-in.** `quotes_api.vault_stub` implements the Vault HTTP endpoints the service calls.
  The service was not run against a HashiCorp Vault server. Before production, run the service against a real
  Vault cluster and repeat the Vault tests.
- **Only AppRole login is implemented.** The design's AWS IAM login for tasks is not built.
- **Database least privilege is not tested.** The test environment issues the superuser role for both serving
  and migrations. The narrower grants in the design (no `UPDATE` or `DELETE` on the ledger for the serving role)
  are described in the design but no test checks them.
- **Deployment files were not run.** `Dockerfile`, `docker-compose.yml`, `nginx.conf` and the CI workflow are
  written. Docker was not available to run them.
- **Outage paths are not tested.** The `503` responses for a Redis or PostgreSQL outage are implemented, but no
  automated test stops either service.
- **Performance was not re-measured on this build.** An earlier build met the 10 ms overhead target at 50 to
  150 requests per second on a single shared processor, and did not meet it at 200. Measure again on the
  hardware in design section 14 before any performance claim.

## How the system can still fail

- **A crash between admission and the ledger write** uses up one unit of the monthly allowance without a charge.
  Nothing reconciles the admission counter, so the loss stays until the month resets. The number of such losses
  is bounded by the requests in flight at the crash.
- **Losing Redis** restarts token buckets full, which allows one further burst. Strikes and blocks are cleared.
  Monthly counters are rebuilt from the ledger, and an in-flight request during the rebuild can be counted twice
  at most once per request in flight.
- **A revocation** is recorded in Redis before PostgreSQL. A Redis loss during a PostgreSQL outage can restore a
  revoked key until the revocation reaches PostgreSQL again.
- **Vault unreachable at start-up** keeps an instance not ready. Other instances keep serving.
- **Vault unreachable while running** keeps running instances working until their database credential expires,
  which is at most one hour. After that, metered calls return `database_unavailable`, and nothing is charged.
- **A pepper rotation** keeps a key valid while any version that signed it is still configured. A version is
  removed only when no key refers to it.

## Not built

- Hourly rollups and a reconciliation job. Usage events can use RabbitMQ (opt-in, see docs/DESIGN_AMENDMENT_RABBITMQ.md); the transactional outbox is not built.
- Ledger partitioning. One table will not hold the full design rate for long.
- Individual operator identities. Every operator action is attributed to the label of the Vault entry used.
- Scheduled plan changes (`effective: next_period`), the key freeze switch, and the probe step for rotation.
- Per-IP throttling of bad credentials, and the degraded mode for a Redis outage. The service fails closed.
- Quota alerts at 80 and 100 per cent of the allowance.
- A customer console, email, invoicing and payments.
- Terraform and AWS deployment.
- Redis high availability and cluster support. The admission script assumes one Redis node.

## RabbitMQ transport (opt-in)

- The RabbitMQ tests need a running broker. They were written and type-checked, but not run in the environment
  where they were written, because no broker could be installed there. Run them before relying on the
  transport.
- A confirmation lost after the broker stored an event refunds the call while the event is still billed.
- Readiness does not check the broker yet.

## HashiCorp Vault (opt-in)

- The bootstrap script and the real-Vault test were written and linted, but not run against a real Vault. The
  container was not reachable from the environment where the code was written. Run the test before relying on it.
- The database roles grant the serving user `DELETE` on the other tables. The rule that it cannot update or
  delete the usage ledger is enforced by a revoke on that table only.
- Development mode loses its configuration on restart. Production needs a sealed, persistent Vault, not configured
  by this script.
