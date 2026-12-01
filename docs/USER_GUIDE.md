# Quotes API: user guide

This guide explains the website and the two kinds of account it has: the **operator** (the owner of the
service, who sees every customer) and the **developer** (a customer, who sees only their own company).

## The website

| Address | What it is |
|---|---|
| `/` | The landing page. It describes the service, the plans and the price, and offers sign-up and sign-in. |
| `/dev` | The developer page. Create an account, sign in, create and revoke keys, and see usage. |
| `/admin/dashboard` | The operator dashboard. Sign in with the operator email and password. |
| `/metrics` | Counts and timings for the API. It needs the operator credential. |

## What the service does

- A developer calls `GET /v1/quote` with a key and receives a price for one instrument.
- Each call is counted. Every call costs **50 paise** (INR 0.50), on every plan.
- Each plan has a rate limit (calls per second) and a monthly allowance:

| Plan | Calls a second | Calls a month |
|---|---|---|
| Free | 5 | 10,000 |
| Pro | 50 | 1,000,000 |
| Scale | 250 | 50,000,000 |

- A call above the rate or the allowance is refused with the time to wait.
- A key can expire in 60 minutes, one day, 30 days, or never. A company may hold up to **10 live keys**.
- A key is shown **once**. The service stores only a keyed digest, never the key itself.

## For developers

### Create an account

1. Open `/dev` and choose **Create account**, or open `/` and choose **Create a developer account**.
2. Enter your company name, your email and a password of at least 12 characters.
3. Your company is created on the **Free** plan, and you are signed in.

### Use the account page

- **Calls this month**, **Left this month**, and **Owed this month (INR)** show your usage in the current month.
  The month starts on the first day, in UTC.
- **Keys** shows how many of your 10 live keys you are using.
- **Create a key:** give it a label, choose its expiry, and press **Create key**. Copy the key at once. It is
  not shown again.
- **Your keys:** each key shows its state (active, being replaced, or revoked), the last four characters,
  and when it expires. **Revoke** stops a key immediately.

### Call the API

```sh
curl -H "Authorization: Bearer <your key>" "http://<website>/v1/quote?symbol=RAR"
```

Keep the key in an environment variable or a secrets store, never in source code.

### Sign out

Press **Sign out**. The session also ends after 8 hours.

## For operators (the admin)

### Sign in

Open `/admin/dashboard` and enter the operator email and password. The session lasts 8 hours. After five
wrong passwords, the email is locked for 15 minutes.

### The dashboard

- **Summary cards:** customers, live keys, active keys, keys being replaced, revoked keys, keys that expire
  within an hour, calls this month, and the amount this month in INR.
- **Customers:** one row per company, showing its plan, its keys (live of total), its calls this month and its
  amount. Use the search box to find a company by name. Use **Previous** and **Next** to move through the list
  25 at a time.
- **Keys:** each key shows its label, state, last four characters, and expiry. A key that is being replaced
  shows "being replaced".
- **New key:** on a company row, press **New key** to create a key for that company. The key is shown once.
- **Delete:** deleting a key asks whether to create a replacement too.
  - **Yes:** the old key keeps working for 15 minutes. The customer's client creates a new key by itself.
  - **No:** the key stops working at once.

The page refreshes every 30 seconds, but only while the browser tab is visible.

### Create a developer account for a company

The operator can create an account for an existing company, so the company's developers can sign in:

```sh
curl -X POST "$QUOTES_WEBSITE_URL/admin/developers" \
  -H "X-Admin-Token: $QUOTES_ADMIN_CREDENTIAL" -H "Content-Type: application/json" \
  -d '{"email": "dev@example.com", "org_id": "<company id>"}'
```

Without a password, one is generated and returned once.

### Create an operator account

```sh
curl -X POST "$QUOTES_WEBSITE_URL/admin/operators" \
  -H "X-Admin-Token: $QUOTES_ADMIN_CREDENTIAL" -H "Content-Type: application/json" \
  -d '{"email": "ops@example.com"}'
```

### Watch the server

- `GET /metrics` gives request counts by route and status, a latency histogram, and sign-in counts for the
  process that answered. Read every instance and add the numbers together.
- The request log, one line per request, is in `demo/out/api.log` on a local demo. On AWS, read it with
  `docker compose logs` on the backend node.

## Terms that appear on the pages

- **Live key:** a key that is active or being replaced.
- **Being replaced:** the old key is still working during its 15-minute overlap.
- **Revoked:** the key has been stopped, and it cannot be used again.
- **Paise:** one hundredth of a rupee. 100 paise is INR 1.00.
