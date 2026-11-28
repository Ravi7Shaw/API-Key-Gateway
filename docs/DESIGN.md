---
title: "Quotes API Access Control Service: Design"
subtitle: "Design for construction"
date: "25 November 2026"
---

# 1. Purpose

This document proposes the design of an access control service for a read-only quotes API. The service decides who may call the API, how often and how much. It meters each billable call, prices it, and gives customers and operators a view of usage.

The defaults in section 3 are adopted. Section 17 records the decisions and the changes from the earlier design. Construction follows this document.

The quotes returned by the API are test data supplied for this work, not a market data feed.

# 2. Assumptions

The design rests on the assumptions below. If any of them is wrong, the design section that depends on it is marked for review.

| ID | Assumption | Affects |
|---|---|---|
| A-01 | Total traffic is at most 200 requests per second at peak, spread over many organisations. | Admission design, performance targets (section 14). |
| A-02 | Each organisation has one plan at a time. A plan defines a rate, a burst, a monthly allowance and a price per call. | Section 6, plans. |
| A-03 | Every billable call costs 50 paise (INR 0.50). The price is the same on every plan. | Metering (section 9). |
| A-04 | "Monthly" means the UTC calendar month. | Period handling (section 7.3). |
| A-05 | The service runs in one region with one primary Postgres database and one Redis deployment. | Architecture (section 5). |
| A-06 | Operators are staff of the data company. Version 1 uses shared admin credentials. Individual operator identities come later. | Interfaces (section 4.5). |
| A-07 | Customers can hold the secret they are given and rotate it without outage, given the overlap period in section 8.3. | Key lifecycle. |
| A-08 | The client's own tests call three fixed endpoints: `GET /v1/quote`, a key-registration endpoint, and `GET /usage`. Their paths and fields are not negotiable. | Interfaces (section 4). |
| A-09 | Customers are billed for calls that were served, not for calls that were attempted. | Metering (section 9.2). |
| A-10 | Email, payments, invoices and a customer console are out of scope for this phase. | Scope (section 5.2). |
| A-11 | HashiCorp Vault is available to the service in production, run by the data company, with integrated storage and automatic unsealing through the cloud provider's key service. | Secret management (section 5.5). |

# 3. Adopted defaults

Each default below is adopted for construction. A different value would change configuration or one rule. It would not change the structure of the service.

| No. | Matter | Adopted position |
|---|---|---|
| C-01 | Key creation | Operators register keys through the registration endpoint. Customers do not self-register. |
| C-02 | Rate-limit store unavailable | Metered calls are refused with 503. Nothing is charged. |
| C-03 | Revocation timing | Effective on the next request, on every instance, in normal operation. |
| C-04 | Rotation overlap | At least 10 minutes after the successor is issued. |
| C-05 | Live keys per organisation | Ten, counting keys in their overlap period. |
| C-06 | Plans | `free`, `pro` and `scale` with the values in section 6.1. |
| C-07 | Price on the free plan | 50 paise per call. Every plan pays the same price. |
| C-08 | Billable routes | `GET /v1/quote` only. Control routes are free. |
| C-09 | Ledger retention | Ledger rows are kept. This service never deletes them. Retention is set by a later policy. |
| C-10 | Block ending | The block ends on its own after its length. An operator may end it earlier. |
| C-11 | Allowance alerts | Not in this phase. |
| C-12 | Operator identity | Version 1 records the admin credential label only. Individual identities come later. |
| C-13 | Production hardware | Four vCPU per API instance, and a separate database host. The targets in section 14 are set for this class. |

# 4. Interfaces

## 4.1 Contract endpoints

The three contract endpoints are fixed by the client's tests.

| Method and path | Purpose | Credential |
|---|---|---|
| `GET /v1/quote` | One billable quote. Optional `symbol` parameter. | API key |
| Key registration (`POST /admin/keys`) | Create a key. Create the organisation as well when a name and a plan are given. The secret is returned once. | Admin credential |
| `GET /usage` | Usage in the current period, the allowance remaining, the amount owed in paise, and a series over a chosen window. | API key, or admin credential with an organisation identifier |

## 4.2 Supporting endpoints

| Method and path | Purpose |
|---|---|
| `POST /admin/orgs` | Create an organisation on a plan. |
| `GET /admin/orgs/{id}` | Organisation, plan, usage and block state. |
| `PUT /admin/orgs/{id}/plan` | Change the plan. Effective on the next request. |
| `POST /admin/orgs/{id}/unblock` | End a block early. |
| `GET /admin/orgs/{id}/abuse` | Warnings, blocks and unblocks, with times. |
| `GET /admin/keys?org_id=` | List an organisation's keys. Secrets are never returned. |
| `POST /admin/keys/{id}/rotate` | Issue a successor key. |
| `POST /admin/keys/{id}/revoke` | Revoke a lineage (default) or a single key. |
| `GET /v1/key/status` | State of the presented key. |
| `POST /v1/usage/stream-ticket` | Issue a single-use ticket for the usage stream. |
| `WS /v1/usage/stream` | Usage updates, warnings and blocks (section 12). |
| `GET /healthz`, `GET /readyz` | Liveness, and readiness with respect to the stores. |

## 4.3 Credentials

A key is presented as a bearer token in the `Authorization` header, or in `X-API-Key`. A key in the query string is refused, because URLs are written to access logs. Operator requests carry an admin credential in a dedicated header. The service verifies it against the operator entries held in Vault (section 5.5.7). Every malformed or unknown key receives the same response, so the response does not reveal which part was wrong.

## 4.4 Errors

Every failure uses one envelope: an `error` object containing a stable `code`, a human-readable `message`, and where relevant `retry_after_seconds` or `resets_at`. Codes are stable and are part of the contract. The codes are listed in section 4.6.

## 4.5 Operator command line

An operator command line tool calls the same admin endpoints as any other client, and has no privileged path. The admin credential is read from the environment or from a file. It is never accepted as a command-line argument, because arguments appear in shell history and in process listings. A newly registered secret is printed once, or written to a file created with owner-only permissions.

## 4.6 Error codes

| Code | HTTP status | Meaning |
|---|---|---|
| `invalid_key` | 401 | Missing, malformed or unknown key, or wrong secret. |
| `key_revoked` | 401 | The key or its lineage was revoked. |
| `key_expired` | 401 | The key's lifetime, or its overlap after rotation, has ended. |
| `invalid_admin_credential` | 401 | Admin credential missing or wrong. |
| `rate_limited` | 429 | Token bucket empty. `Retry-After` is in whole seconds. |
| `quota_exceeded` | 429 | Monthly allowance used. `resets_at` is the start of the next UTC month. |
| `abuse_blocked` | 429 | Organisation temporarily blocked. `Retry-After` gives the end of the block. |
| `symbol_not_found` | 404 | No instrument matches the symbol. Not billed. |
| `would_exceed_quota` | 409 | A downgrade below usage already recorded. Requires confirmation. |
| `too_many_live_keys` | 409 | The organisation holds the maximum number of live keys. |
| `request_in_progress` | 409 | A request with the same idempotency key is still running. |
| `already_billed` | 409 | The request was served earlier and its response was lost. It is not billed again. |
| `ledger_unavailable` | 503 | The usage record could not be saved. Nothing was charged. |
| `limiter_unavailable` | 503 | The rate-limit store is unavailable. Nothing was charged. |
| `database_unavailable` | 503 | The database is unavailable. |
| `revocation_pending` | 503 | The revocation is in effect but not yet recorded. Repeat the command. |

## 4.7 Response headers

Served responses carry `RateLimit-Limit` (the plan's rate per second), `RateLimit-Remaining` and `RateLimit-Reset`. Rate-limit refusals carry `Retry-After`. A rejection that counts as a strike carries `X-Abuse-Warning`, whose value states the strike number out of three. Every response carries `X-Request-Id`, which the client may supply.

# 5. Scope and architecture

## 5.1 Scope

The service covers organisations and plans; key registration, rotation and revocation; rate limiting and monthly allowances; metering and the amount owed in paise; abuse warnings and temporary blocks; usage reporting over HTTP and WebSocket; and the operator command line.

## 5.2 Out of scope

Invoicing, payment collection and tax. A customer-facing console. Email. Single sign-on. Operator logins with individual identities. Multi-region operation. Overage billing. Alerts (C-11).

## 5.3 Components

![Components. Solid lines show the request path. Dashed lines show secret retrieval and background updates.](fig_arch.png)

| Component | Responsibility | State |
|---|---|---|
| Load balancer | Spreads requests across API instances. Does not retry metered routes. | None |
| API instances (stateless, several) | Authentication, admission, serving, ledger writes, usage updates, administration. | None durable |
| Rate-limit store (Redis) | Fast shared decisions: key and plan lookups, token buckets, monthly counters, strikes and blocks, tickets, idempotency placeholders, update messages. | Decision state. Can be rebuilt from the database, except strikes and blocks. |
| Database (Postgres) | Plans, organisations, keys, the usage ledger, abuse and audit records. | The source of truth. |
| HashiCorp Vault | Pepper versions, operator credentials, database credentials and the service's own authentication. | Secrets. Issues short-lived leases. |

## 5.4 Principles

Three principles govern the design. Billing correctness must not depend on the fast store, so the database holds the truth and the fast store can be rebuilt. No response is sent before the usage it reports is committed. Every decision that can be taken once is taken in one atomic step, so instances cannot disagree.

## 5.5 Secret management

HashiCorp Vault holds every secret the service uses. The service reads secrets at start-up and renews the leases it holds while it runs. No secret is written to disk, passed as a command-line argument, placed in an environment variable in production, or written to a log. Decisions D-30 to D-33 govern its use.

### 5.5.1 Secrets and their paths

| Secret | Vault engine and path | Used for | How it changes |
|---|---|---|---|
| Pepper versions | Key/value (version 2), `quotes-api/pepper` | Keyed digests of key secrets | Two-phase rotation (section 5.5.6). |
| Operator credentials | Key/value (version 2), `quotes-api/operators` | Verifying admin requests | Overlap with expiry per entry (section 5.5.7). |
| Serving database role | Database engine, `quotes-api` | Reads, key updates and ledger inserts | New dynamic credential on each lease (section 5.5.4). |
| Migration database role | Database engine, `quotes-api-migrator` | Schema changes, in the migration job only | New credential per job run. |
| Service identity | Authentication method: AWS IAM in AWS, AppRole locally | The service's own login to Vault | Renewed automatically (section 5.5.2). |

### 5.5.2 How the service authenticates to Vault

In AWS, each API task authenticates with the IAM method, using its task role. Vault binds the role to the task role's ARN, so no secret is needed to start. Locally, the service authenticates with AppRole. The role identifier is configuration, and the secret identifier is delivered by the local compose file. That delivery method is for development only.

The Vault token issued to a service instance lasts one hour and cannot be renewed beyond four hours. The service renews it at half its lifetime. If renewal fails, the service authenticates again with backoff.

### 5.5.3 Policies

| Policy | Grants |
|---|---|
| `quotes-api-read` | Read the pepper and operator paths. |
| `quotes-api-db` | Read the serving database role. |
| `quotes-api-migrate` | Read the migration database role. Attached to the migration job only. |
| `quotes-api-operator` | Write new versions and entries, and read metadata. Held by the people who rotate secrets. |

No service policy grants delete, list or write on the service's own paths. A compromised instance therefore cannot change or remove the secrets it reads.

### 5.5.4 Database access

Vault's database engine creates the database roles. Each lease is issued for one hour, and the maximum is 24 hours. The serving role has the narrowest rights the service needs:

- `SELECT` and `INSERT` on `usage_events`, with no `UPDATE` and no `DELETE`. The ledger cannot be edited or deleted through this role.
- `SELECT`, `INSERT` and `UPDATE` on `api_keys`, for rotation state and digest upgrades.
- `SELECT` and `INSERT` on `organizations`, `plans`, `plan_versions` and `org_plan_history`, and `UPDATE` on `org_plan_history` to close a period.
- `INSERT` on `abuse_events` and `audit_events`, and `SELECT` on `audit_events`.

The migration role holds the schema-changing rights, and only the migration job can use it. The service never runs schema changes (section 16.1).

At two thirds of a lease's lifetime, the service requests a new credential and opens a second connection pool with it. New requests use the new pool. The old pool drains as its connections close, and the old lease is revoked at shutdown. No request is interrupted by a credential change.

### 5.5.5 Automatic behaviour

The table below lists every behaviour that happens without an operator. Each has a trigger and a bound.

| Behaviour | Trigger | Bound | If it fails |
|---|---|---|---|
| Vault token renewal | Half of the token's lifetime | Token lifetime one hour | Authenticate again with backoff. Running requests are unaffected until the token expires. |
| Database lease renewal | Two thirds of the lease's lifetime | Lease one hour, maximum 24 hours | Request a new credential and swap the connection pool. If that fails, new database connections fail after expiry. |
| Pepper refresh | Every five minutes, and at start-up | A new version is visible to every instance within five minutes | Keep the last good set and record the failure. |
| Pepper promotion | Fifteen minutes after a new version is first seen | Promotion never happens earlier than two refresh intervals | The new version is used for verification only, and new keys are not signed with it. |
| Digest upgrade | A successful check under a non-current pepper version | Once per key | The key keeps working under its old version. |
| Retirement check | Every hour | A version is retired only when no key record refers to it | The version stays in the verification set. |
| Operator credential expiry | Each entry's expiry time | The entry is refused after it | Operators are told by the audit record that an entry has expired. |

### 5.5.6 Pepper rotation

Rotation is two-phase, so no instance ever signs a key that another instance cannot verify.

1. An operator writes a new pepper version to Vault.
2. Within five minutes every instance loads it, and uses it only to verify keys.
3. Fifteen minutes after the first instance sees it, the service promotes it. From then on new keys are signed with the new version.
4. When a key is checked successfully under an older version, the service writes a new digest under the current version. The write is conditional on the old values, so two instances cannot both upgrade one key inconsistently.
5. An older version is retired only when no key record refers to it. The service refuses retirement while any key still refers to the version.

If an instance cannot reach Vault for more than fifteen minutes, it may not have the new version. It then refuses only the keys that were signed with that version. The refusal is limited to that instance and ends when Vault is reachable again.

### 5.5.7 Operator credentials

Each operator entry in Vault has a label, a value stored as a digest, and an expiry time. An operator who rotates a credential adds a new entry. Both entries are valid for 24 hours, and the old entry then expires automatically. Admin requests are verified in constant time against every entry that has not expired. The audit record names the label of the entry used. It never names the value.

### 5.5.8 Start-up and outage rules

An instance becomes ready only after it has authenticated to Vault, read the pepper and operator paths, and obtained a database credential. If any of these fails, the instance stays not ready. The other instances continue to serve.

A running instance continues to work through a Vault outage for as long as its token and its database lease are valid. Its pepper set and operator entries stay as last loaded. A database lease that cannot be renewed fails only after it expires. Because the lease is one hour, a Vault outage longer than an hour stops metered calls with `database_unavailable`. Nothing is charged for those calls.

Vault development mode is used only in the local compose stack. A development server issues a root token with no lifetime. The service refuses a token that has no lifetime when it runs in the production configuration.

### 5.5.9 Audit

Vault's audit device is enabled, and it records every request with its identifiers hashed. The service's own audit records carry the credential label, the organisation and the request identifier.

# 6. Plans and limits

## 6.1 Plans

| Plan | Rate per second | Burst | Monthly allowance (calls) | Price per call |
|---|---|---|---|---|
| `free` | 5 | 10 | 10,000 | 50 paise |
| `pro` | 50 | 100 | 1,000,000 | 50 paise |
| `scale` | 250 | 400 | 50,000,000 | 50 paise |

These values are adopted as C-06. They span the expected traffic in A-01.

## 6.2 Plan versions

A plan version holds the limits and the price. A version is never edited. A change of any value creates a new version, and the organisation's history records which version applied at each time. A past charge can therefore always be explained by the version in force when it was made.

## 6.3 Changing a plan

A plan change takes effect on the next request on every instance. An upgrade takes effect at once. A downgrade whose allowance is below usage already recorded in the current month requires explicit confirmation. Without confirmation the change is refused. With confirmation, the lower allowance applies immediately, so the organisation is refused until the month resets. Scheduled changes, effective at the next month, are a possible extension and are not part of this design.

# 7. Admission

Admission is the decision taken before a request is served. It determines whether the request may proceed, and if not, the reason for the refusal and the time before a retry is allowed.

## 7.1 Checks, in order

For a request on a metered route, the decision checks, in this order:

1. The key is well formed and its digest matches a stored key, under any configured pepper version.
2. The key is not revoked, and has not passed its retirement or expiry time.
3. The organisation is not blocked for abuse.
4. The monthly allowance has not been used up.
5. The token bucket holds at least one token.

A failed check stops the sequence. A refused request is not charged and consumes no tokens. The first failure determines the error code.

## 7.2 Token bucket

Rate limiting uses a token bucket per organisation. The bucket holds at most the burst size. It refills at the plan's rate per second, computed from the elapsed time since the last refill. Tokens are stored as integer millitokens, so refill arithmetic is exact and never drifts. A call takes one token. A call that finds the bucket empty is refused with a retry time equal to the time until one token is available, rounded up to a whole second.

## 7.3 Clock and period

Every decision uses the clock of the fast store, not the clock of the instance that received the request. All instances therefore agree on the time, and on the period, at every boundary. The period is the UTC calendar month (A-04). A request arriving at 23:59:59.9 on 30 November belongs to November. The next request, at 00:00:00.1 on 1 December, belongs to December, and its allowance is new.

## 7.4 One atomic decision

Checks 1 to 5 and the resulting state changes are made in one atomic operation in the fast store. Two instances cannot both spend the last token, and cannot both spend the last unit of allowance. The operation makes one round trip to the store. The decision is made by the store, and the instance only carries out its result.

## 7.5 When counters are lost

Monthly counters and token buckets exist in the fast store. If a counter is missing, the design does not assume zero. The decision asks the instance to seed the counter from the ledger for the current period, and then decides again. A cache loss therefore cannot give a customer a new allowance. Token buckets cannot be recovered exactly. After a loss they restart full, which allows one further burst. This is stated as a known effect in section 13.

## 7.6 Rejected requests and polite clients

A refused request never consumes tokens, and is never billed. A client that waits for the retry time it was given is never penalised. Section 10 describes how repeated refusals are treated.

# 8. API keys

## 8.1 Format

A key has the form `qk_<key_id>.<secret>`. The key identifier is 12 characters from lowercase Crockford base32. It is not secret, and it is used for lookups. The secret is 32 random bytes, encoded in base64url, giving 43 characters. The format lets a malformed key be refused without consulting any store.

## 8.2 Storage

The database stores the key identifier, the organisation, the lineage, the state, a digest of the secret, the pepper version, the last four characters of the secret, timestamps and a label. The digest is HMAC-SHA256 of the secret under a pepper held outside the database. The secret itself is never stored, so a stolen copy of the database contains no usable key. Pepper versions are held in Vault and rotated as section 5.5.6 describes. New keys are signed with the promoted version. A key checked under an older version has its digest upgraded to the current version on success.

Slow password hashes are not used. The secret carries 256 bits of randomness, so guessing is infeasible without the pepper, and a slow hash would add latency without adding protection.

## 8.3 Registration and rotation

Registration creates a key and returns the secret once. Rotation creates a successor in the same lineage. The current key moves to a retiring state with a retirement time at least 10 minutes ahead (C-04). Both keys work until that time. After it, the old key is refused on every instance at the same moment. A managed key keeps the length of its lifetime across rotations. The design has no probe step before retirement (change P-4). The overlap period serves the same purpose, at the cost of a longer window in which two keys work.

## 8.4 Revocation

Revocation has two scopes. The default revokes the whole lineage, so a thief holding any key in a rotated chain loses all of them. The narrower scope revokes one key.

Revocation first records the change in the fast store, so the next request on any instance is refused at once. It then commits the change to the database. If the database commit fails, the operation reports `revocation_pending`, and the operator repeats the command. Repeating is safe, because revocation is idempotent. No process clears a revocation record once written.

## 8.5 Expiry and limits

A managed key may carry an expiry time, after which it is refused. No process deletes expired records. An organisation may hold ten live keys, counting keys in their overlap period (C-05).

# 9. Metering and pricing

## 9.1 The ledger

The usage ledger holds one row for each served billable call. A row records the request identifier, the organisation, the key, the time, the period, the route, the cost in calls, the unit price in paise, the amount in paise, the plan version, and the idempotency key where one was supplied. The ledger is the only source of truth for usage and for amounts.

The row is committed before the response is sent (principle 5.4). A customer therefore never receives a response that is not billed.

## 9.2 What is billed

A call is billed when it is served on a metered route. Only `GET /v1/quote` is metered (C-08). A call that is admitted but not served is refunded. This covers an unknown symbol, and a ledger write that fails. A refund returns the call to the allowance. It does not restore tokens, because a token is spent on the attempt, and the rate limit protects the service whether or not the call was served.

## 9.3 Price and amount

The price is 50 paise per call (A-03). It is stored as a whole number of paise in the plan version, and copied into each ledger row when the call is admitted. Amounts are sums of whole paise, so no floating-point value is involved.

Example: 412,873 served calls at 50 paise each is 20,643,650 paise, which is INR 206,436.50. The service reports amounts. It does not issue invoices.

## 9.4 Idempotency

A client may send an idempotency key with a billable request. The first attempt is admitted and served. Its response is stored for 24 hours. A repeat with the same key receives the stored response, marked as a replay, and is not billed again. While the first attempt is still running, a repeat is refused with `request_in_progress`. A running marker lasts 60 seconds, so a crashed attempt cannot block a key for a day. If the first attempt was served and its response was lost before storage, a later repeat is refused with `already_billed`, because the ledger already holds the row.

## 9.5 Usage figures

The usage figures reported to customers come from the ledger. The design also keeps a running total in the fast store, incremented after each ledger commit, so that usage updates do not need to scan the ledger. That total is never ahead of the ledger. Once a minute per organisation, it is re-derived from the ledger, which bounds any drift caused by a crash.

# 10. Abuse protection

## 10.1 Purpose

Rate limits protect the service from load. They do not, by themselves, stop a client that keeps sending requests which are refused. Such a client consumes network and processing capacity while being billed nothing, so something further is needed.

## 10.2 Rule

A refusal counts as a strike only when it arrives before the retry time given by the previous refusal has passed. A client that waits for its retry time is never struck. A client that retries straight away is.

At most one strike is recorded per organisation per minute, so one burst inside a minute counts once. Strikes expire after one hour without a refusal.

| Strike | Response to the client | Effect |
|---|---|---|
| 1 | `rate_limited`, `X-Abuse-Warning: strike=1 of 3` | Warning. Event sent on the usage stream. |
| 2 | `rate_limited`, `strike=2 of 3` | Warning. |
| 3 | `rate_limited`, `strike=3 of 3` | Final warning. The next strike blocks. |
| 4 | `abuse_blocked`, retry after 900 seconds | Block for 15 minutes. Nothing charged. |
| Block starts within 24 hours of the previous block ending | `abuse_blocked`, retry time doubled | Block length doubles, up to 24 hours. |

This rule replaces the wording in the earlier design. In that wording, every refusal in a minute counted as a strike, so a client that waited for its retry time could still be struck. The change is recorded as P-1 in section 17. The earlier wording would have penalised a well-behaved client for hitting its limit once.

## 10.3 Scope and effects

A block applies to the organisation, because limits apply to the organisation (D-01). A blocked request is refused before any token or allowance is touched. Warnings and blocks are recorded in the abuse record. An operator can end a block early, and ending a block does not reset the doubling for a repeat block.

Bad credentials are not strikes. Throttling of repeated bad credentials per network address is a separate control and is listed in section 18.

# 11. Plans and organisations: data model

| Table | Purpose | Key notes |
|---|---|---|
| `plans` | Plan names. | |
| `plan_versions` | Limits and price for each version. | Immutable. Unique per plan and version. |
| `organizations` | Customer accounts. | Refers to the current plan version. |
| `org_plan_history` | Each plan version used, with start and end times. | Records every change. |
| `api_keys` | Key records. | Digests only. Last four characters kept for support. |
| `usage_events` | The ledger. | Unique on organisation and idempotency key where present. Retention per C-09. |
| `abuse_events` | Warnings, blocks and unblocks. | Append only. |
| `audit_events` | Administrative actions. | Records the credential label and the request identifier. |

The fast store holds decision state only. Its names and purposes are listed in appendix B. Every fast-store value can be rebuilt from the database, except strikes, blocks and bucket levels, which section 13 describes.

# 12. Usage reporting and updates

## 12.1 Usage report

`GET /usage` returns the plan in force, the start and end of the period, the calls used, the allowance remaining, the amount in paise and its currency, the reset time, a series of calls and amounts over the requested window bucketed by hour or day, a breakdown by key, and the time of the response. Customers see their own organisation. Operators name the organisation.

## 12.2 Usage updates over WebSocket

A console, or a customer's dashboard, receives usage updates over WebSocket.

1. A ticket is requested with the key or the admin credential. The ticket lasts 60 seconds and works once.
2. The client connects, and presents the ticket in a protocol header. The ticket never appears in a URL.
3. The server sends messages: usage updates, warnings and blocks. Each carries a sequence number that rises by one per organisation.
4. A stream belonging to a revoked key is closed with code 1008 promptly, and in any case within 25 seconds.

A usage update follows the ledger commit it reports, and never precedes it. Updates are coalesced to at most one per organisation per second.

Pub/sub delivery is not retried. A client that reconnects, or sees a gap in sequence numbers, reads `GET /usage` before relying on the stream again. The stream is a convenience. The report is the record.

# 13. Failure behaviour

| Failure | Behaviour | Customer impact |
|---|---|---|
| One API instance stops | In-flight requests fail. Other instances serve. Committed rows remain. | Affected requests retry. |
| Rate-limit store stops | Metered calls refused with `limiter_unavailable`. Nothing charged. | Calls fail until the store returns. |
| Rate-limit store restarts empty | Keys and plans reload from the database on demand. Counters are rebuilt from the ledger. Token buckets restart full. Strikes and blocks are cleared. | One further burst is possible. A block in force is cleared. The abuse record keeps the history. |
| Database stops | Metered calls refused with `ledger_unavailable`. Revocation returns `revocation_pending`. Admin and usage routes fail. | Calls fail until the database returns. |
| Ledger write fails for one call | The call is refunded and refused. | Retry. |
| Retry after a lost response | Stored response replayed, or `already_billed` returned. | Not billed twice. |
| Crash between admission and ledger write | The allowance unit is lost. The call is not billed. | Under-count of allowance, bounded by requests in flight at the crash. |
| Vault unavailable when an instance starts | The instance stays not ready. Other instances serve. | None. |
| Vault unavailable while instances run | Running instances continue on their loaded pepper and operator entries, and on their database lease until it expires. | None until the lease expires. |
| Database lease cannot be renewed before expiry | New database connections fail after expiry. Metered calls return 503 `database_unavailable` and nothing is charged. | Calls fail until a credential is issued. |
| Vault unreachable for more than fifteen minutes during a pepper rotation | The instance refuses only keys that were signed with the new version. | Those keys fail on that instance until Vault is reachable. |
| Revocation recorded in the store, database unavailable, then store restarts empty | The revoked key can work again until the revocation reaches the database. | Window equal to the database outage. Accepted in this design and stated in the customer documentation. |

# 14. Performance

## 14.1 Target

Admission and metering together add at most 10 ms at the 95th percentile, at 200 requests per second, compared with a route that does the same work without them.

## 14.2 Budget

The budget allocates the 10 ms across the stages below. Each figure is an allowance for design and review. Measurement under section 14.3 confirms or revises it.

| Stage | Allowance at p95 | Notes |
|---|---|---|
| Parse the key and compute the digest(s) | 0.5 ms | One keyed digest per configured pepper version, at most two in normal operation. |
| Atomic decision in the fast store | 1.5 ms | One round trip, including the script's work. |
| Ledger commit | 4.0 ms | One row, committed before the response. The largest single item. |
| Response assembly and bookkeeping | 0.5 ms | Headers and the usage-total update. The update to clients is sent after the response. |
| Headroom | 3.5 ms | Covers queueing, scheduling and variance. |
| **Total** | **10.0 ms** | |

If the measured total exceeds the allowance, the ledger commit is the first stage to change. The first candidate is batching ledger commits, so that several requests share one transaction. The second is a lighter write path for the ledger row. Other stages are changed only if their measured cost is above their allowance.

## 14.3 Verification

The target is verified by measurement on hardware of the class set in C-13, not by estimation. The measurement uses an open-loop load generator running on separate hardware, so that the generator does not compete with the service for processor time. Each measurement has a warm-up, a measured window of at least five minutes, and at least three repeats. The result reports the median and the range. The baseline route and the full service are measured in the same configuration. The difference between them is the admission and metering overhead.

## 14.4 Consequence for planning

A single shared processor cannot demonstrate the target, because the load generator, the database and the service compete for it. The verification environment must therefore be specified before any performance claim is made.

# 15. Security

- Keys are stored only as keyed digests. A stolen database holds no usable key.
- Pepper versions are rotated in Vault without re-issuing keys (section 5.5.6).
- Operator credentials are held in Vault, compared in constant time, and expire automatically (section 5.5.7). They are never read from arguments.
- Each service instance holds only the database rights in section 5.5.4. The ledger cannot be edited or deleted through the serving role.
- No secret is written to disk. Development secrets, including the development Vault server, are refused in the production configuration.
- Credentials never appear in URLs, in logs, or in responses other than the one that returns a new secret.
- Every malformed or unknown key receives the same response.
- Test-only switches are refused in production, or ignored unless the environment is test.
- TLS is required at the load balancer. Certificate management is out of scope for this design.
- Not in this phase: individual operator identities, multi-factor authentication for operators, tamper-evident audit records, throttling of bad credentials per network address.

# 16. Operations

## 16.1 Deployment unit

One container image runs the API, the migration job and the operator command line. Three API instances run behind the load balancer by default. A migration job runs once per deployment, before the instances start. The instances never run migrations on start-up.

## 16.2 Load balancer

Least-connections balancing across instances. Retries are disabled on metered routes, because a retry after the first instance committed a ledger row would bill the call twice. WebSocket connections use the upgrade path. Idle timeout is 60 seconds, and the service sends keep-alive pings inside that window.

## 16.3 Configuration

The following are configuration, not code: plan limits, the Vault address and authentication method, the Vault paths, the overlap period, the strike thresholds, the block lengths, the usage-update interval, and the environment name.

## 16.4 Continuous integration

Every change runs formatting and lint checks, strict static type checking over all source and tests, a check that no suppression comments are present, the database migrations, and the test suite against real Postgres and Redis.

## 16.5 Change in requirements

The brief expects one requirement change during the month. The design isolates the likely ones. A change of price or of allowance is a new plan version. A change of strike thresholds or block lengths is configuration. A change in the set of billable routes is a change to a single list. A change in the plan model, such as overage billing, is a design change and requires a new review.

# 17. Decisions and changes

The decisions below apply throughout this document. Each is numbered so that it can be cited. Decisions marked *changed* differ from the earlier design. Section 17.1 gives the reason for each change.

| ID | Decision | Reason |
|---|---|---|
| D-01 | Limits belong to the organisation, not to each key. | Per-key limits would let a customer multiply the allowance by creating keys. |
| D-02 | The period is the UTC calendar month, decided by the fast store's clock. | One clock gives every instance the same period at every boundary. |
| D-03 | Quota is a hard stop. No overage in this phase. | The simplest correct behaviour. Overage can be added as a plan flag. |
| D-04 | Only served responses on metered routes are billed. An admitted call that is not served is refunded. | Customers pay for what they receive. |
| D-05 | A refused request consumes no tokens and is not billed. | A client that backs off is not penalised. |
| D-06 | Rate and quota refusals both return 429 with distinct codes, a retry time, and a reset time in the body. | One client code path can handle both and still tell them apart. |
| D-07 | Keys are 256-bit random secrets. Only a keyed digest is stored. Slow password hashes are not used. | See section 8.2. |
| D-08 | The fast store holds decision state. The database holds the truth. | Decisions must be fast and shared. Billing must survive a cache loss. |
| D-09 | Billing does not depend on the fast store. Its counters are rebuilt from the ledger. | Correctness must not depend on a cache. |
| D-10 | No response is sent before its ledger row is committed. | A customer never receives unbilled output. |
| D-11 | If the fast store is unavailable, metered calls are refused. Nothing is charged. *Changed (P-3).* | C-02. Fail-closed is the conservative default. |
| D-12 | Keys do not expire unless created with a lifetime. | Customers' systems should not stop on a timer they did not set. |
| D-13 | Rotation issues the successor at once. The old key stops after at least 10 minutes. *Changed (P-4).* | Running systems keep working while they switch. |
| D-14 | Revocation has a lineage scope (default) and a key scope. | Revoking one key of a rotated pair leaves the other usable. |
| D-15 | Revocation is recorded in the fast store before the database commit, and is never cleared. | A revoked key must stop working at once, on every instance. |
| D-16 | Plan limits are immutable versions. | Past charges can always be explained. |
| D-17 | Pub/sub messages are hints. The ledger is the truth. | Pub/sub does not retry. |
| D-18 | Version 1 uses shared admin credentials, held in Vault. | Individual identities come later (C-12). |
| D-19 | Admin credentials come from Vault and never from a command-line argument. | Arguments appear in shell history and process listings. |
| D-20 | The idempotency key is honoured for 24 hours. A running attempt blocks repeats for 60 seconds. | Safe client retries. |
| D-21 | Credentials travel in headers only. | URLs are logged. |
| D-22 | Control routes are free. | Checking usage must not use the allowance. |
| D-23 | Ledger rows are kept. Retention is set by a later policy (C-09). | Deleting usage records needs a policy first. |
| D-24 | The load balancer does not retry metered routes. | A retry could bill a call twice. |
| D-25 | Each billable call costs 50 paise, the same on every plan. | The brief fixes one price. |
| D-26 | The price is a field of the plan version, copied into each ledger row. | Disputes are answered from the ledger alone. |
| D-27 | A browser opens the usage stream with a single-use ticket. | Browsers cannot set headers on a WebSocket handshake. |
| D-28 | Three warnings, then a block. Strikes are counted as in section 10.2. *Changed: a strike requires an early retry (P-1).* | Patient clients must not be penalised. |
| D-29 | Static checks are strict. No suppression comments, no ignore lists, and no per-file exemptions. The pylint complexity and magic-number rules are not used. *Changed: those rules are excluded (P-2).* | The excluded rules would require named constants for every HTTP status code in the tests. |
| D-30 | HashiCorp Vault is the only store for secrets. Nothing is written to disk. | One place to audit, rotate and revoke secrets. |
| D-31 | The service uses dynamic database roles with the narrowest rights in section 5.5.4. The ledger cannot be edited or deleted through the serving role. | Ledger integrity does not depend on application code alone. |
| D-32 | Pepper rotation is two-phase and automatic. Digests are upgraded on use, and a version is retired only when no key refers to it. | No key is lost during rotation, and no instance signs what another cannot verify. |
| D-33 | Operator credentials are held in Vault with a 24-hour overlap and an expiry per entry. | Rotation without an outage, and no credential that outlives its use. |

## 17.1 Changes from the earlier design

Five changes depart from the earlier design. Each is stated with its reason and its effect.

| Ref | Change | Reason | Effect |
|---|---|---|---|
| P-1 | Strikes count only refusals that arrive before the previous retry time. | The earlier wording penalised clients that waited. | A well-behaved client is never struck. Section 10.2. |
| P-2 | Pylint complexity and magic-number rules are excluded from the static checks. | They flag HTTP status codes in tests. | Static checks stay strict without named constants for status codes. |
| P-3 | Fail closed when the fast store is unavailable (D-11). The earlier design proposed serving with per-instance limits. | Conservative default (C-02). | Metered calls are refused during a store outage. Nothing is charged. |
| P-4 | Rotation issues the successor at once. The probe step before retirement is removed. | The probe needed a pending state and extra endpoints. The overlap period serves the same purpose. | Rotation needs no extra endpoints. Both keys work during the overlap. |
| P-5 | Vault is adopted in full. Version 1.0 had deferred it. | Secrets need one controlled store, automatic rotation and audit. | Section 5.5 and decisions D-30 to D-33. |

# 18. Alternatives considered

| Alternative | Why it was not chosen |
|---|---|
| Count usage only in the fast store | A cache loss would reset billing. Billing must survive it. |
| Stateless signed tokens as keys | A signed token cannot be revoked immediately, and revocation is required (D-15). |
| Per-key limits | A customer could multiply the allowance by creating keys (D-01). |
| Overage billing in version 1 | Adds a pricing decision the brief does not make. It is a plan flag that can be added later. |
| Fixed-window rate limit | Allows bursts at window boundaries that exceed the intended rate. The token bucket has no such boundary. |
| Leaky bucket | Equivalent for this purpose, with no burst allowance. The token bucket matches the plans in section 6. |
| Slow password hash for keys | Adds latency with no protection for a 256-bit random secret (section 8.2). |
| Floating-point money | Rounding errors accumulate across millions of rows. Whole paise add exactly. |
| Polling for usage | Adds load for every open console. Updates arrive within a second over WebSocket. |
| Server-sent events for usage | Also suitable, but the brief asks for WebSocket. |
| A cluster for the fast store | Needs key-naming rules that complicate the atomic decision. A single primary with replicas is simpler and is sufficient at the stated traffic. |
| A message queue and outbox for metering | Adds components whose failure modes are harder to reason about than the direct ledger write. Deferred until the measurements in section 14 require them. |
| Batched ledger writes in version 1 | Candidate for the performance budget (section 14.2). Adopted only if measurement requires it. |
| Retries at the load balancer | Could bill a call twice (D-24). |
| Secrets in environment variables only | No rotation, no lease, no audit, and values are visible to anyone who can read the process environment. |
| Cloud secret manager alone | Provides rotation for database passwords, but not dynamic per-instance roles with one policy model. The data company would also need a second store for the local environment. |
| Vault for every secret (adopted) | One policy model, dynamic database roles, leases, and audit in one place. The cost is operating a Vault cluster, which section 19 records. |

# 19. Risks

| Risk | Effect | Mitigation |
|---|---|---|
| Performance target depends on hardware | The 10 ms target may not hold on the production hardware. | Section 14.3. Verify before claiming. |
| Customer confusion over the strike rule | Customers may believe a single warning is a fault. | Document the rule in the API reference. Clear warnings. |
| Loss of the fast store | One burst and cleared blocks. | Section 13. Accepted and stated. |
| Growth of the ledger | Slower usage queries and larger storage. | Retention policy (C-09). Partitioning when volume requires it. |
| Single operator credential | Any holder can act for all operators. | Individual identities are the first deferred item. |
| Vault availability and operation | A Vault outage limits start-up and, after an hour, database access. | Section 5.5.8. Vault runs with integrated storage and automatic unsealing. Monitoring and runbooks are part of construction. |
| Requirement change mid-month | Rework of a plan or a rule. | Section 16.5 isolates the likely changes. |

# 20. Next steps

## 20.1 Construction order

Construction follows this design. It proceeds in the following order, and each step ends with an internal review.

1. Schema, plans and organisations, with migrations.
2. Vault integration: authentication, policies, the serving and migration database roles, pepper versions and operator entries.
3. Key registration, digests and the key lifecycle.
4. The admission decision and the token bucket, tested with several instances against a real store.
5. Metering, the ledger, refunds and idempotency.
6. Usage reporting, updates over WebSocket, and the abuse rule.
7. The operator command line.
8. Deployment files and the continuous integration pipeline.
9. Performance verification, on the hardware in C-13.

Nothing in steps 1 to 9 is treated as proven until the verification in section 21 has been run and reviewed.

# 21. Verification plan

Each guarantee in the brief is linked to a verification that will be written before the guarantee is claimed.

| Guarantee | Verification to be written |
|---|---|
| Limits are correct with several instances | Concurrent requests spread over several instances. The number admitted must equal the bucket plus the refill over the measured time. Admitted requests must equal ledger rows. |
| The allowance is exact and resets at the month boundary | A plan with a small allowance is used to the limit. The next request is refused. Requests at the boundary fall in the correct period. |
| A stolen database reveals no usable key | A search of every stored value for each issued secret, and a test that presenting a stored digest as a key is refused. |
| Usage matches requests served across a restart | One instance is stopped under load. Every successful response has one ledger row, and no row is duplicated. |
| Losing the fast store grants no allowance | The counters are removed during a run. The allowance is still respected. |
| Warnings and blocks follow the rule | A scripted client reproduces each strike and block at the stated times, and a well-behaved client is never struck. |
| Retries are not billed twice | Repeated requests with the same idempotency key produce one ledger row, and identical replayed bodies. |
| Rotation keeps running systems working | The old and new keys both work during the overlap. The old key is refused on every instance after it. |
| Revocation takes effect at once on every instance | A revoked lineage is refused on every instance in the next request. |
| Plan changes apply at once | An upgrade is effective on the next request. A downgrade below usage is refused without confirmation. |
| Vault failure at start-up | An instance with Vault unreachable never becomes ready. Other instances serve. |
| Pepper rotation under load | A new version is added while requests run. No key is refused on any instance. Digests are upgraded once per key. A version is refused for retirement while any key refers to it. |
| Database credential renewal | Leases renew before expiry, and no request fails during a swap. |
| Least privilege | The serving role cannot run schema changes, update or delete ledger rows, or read operator entries. |
| Operator credential overlap | Old and new entries are both accepted for 24 hours. The old entry is refused after it expires. |
| Limiter overhead is within 10 ms at p95 at 200 requests per second | The measurement in section 14.3, on the hardware in C-13. |

# Appendix A. Glossary

Terms are defined in section 2 and are used with those meanings throughout.

# Appendix B. Fast-store names

| Name | Holds | Lifetime |
|---|---|---|
| Key record, by key identifier | Organisation, lineage, state, digest, pepper version, retirement and expiry times | Until deleted. Rebuilt on demand. |
| Plan record, by organisation | Rate, burst, allowance, price, plan version | Rebuilt on demand. |
| Token bucket, by organisation | Remaining millitokens and the last refill time | Long-lived. |
| Monthly counter, by organisation and period | Admitted and refunded counts | Forty days. |
| Served total, by organisation and period | Calls and amount served, for usage updates | Forty days. |
| Abuse record, by organisation | Strikes, strike minute, last refusal, retry-until time, block end, block length | Until cleared. |
| Idempotency record, by organisation and key | A running marker, then the stored response | 60 seconds, then 24 hours. |
| Stream ticket, by digest | Organisation and key identifier | 60 seconds. |
| Stream sequence, by organisation | Next sequence number | Until deleted. |
| Negative lookup, by key identifier | Marker that the key is unknown | 30 seconds. |
