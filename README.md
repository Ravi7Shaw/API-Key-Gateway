# Quotes API access control: demo package

This package contains the access control service for a read-only quotes API, a client that customers install,
and a demonstration that runs the whole service on one machine. The design is in `docs/`.

| Folder | For | What it contains |
|---|---|---|
| `client/` | Customers | `setup.py`, which saves a key and checks that the service works, and the `quotes_client` library |
| `demo/` | Whoever runs the demonstration | `start_demo.py`, which starts Vault (stub), PostgreSQL schema, the API and a demo customer |
| `src/`, `migrations/`, `tests/` | Engineers | The service, its database migrations and its tests |
| `docs/` | Reviewers | The design (version 1.1) and its architecture figure |

## Requirements

- Python 3.11
- PostgreSQL 15 (16 also works), running locally, with a role `quotes` and password `quotes`
- Redis 7, running locally on port 6379

Create the demo database once:

```sh
createdb -O quotes quotes_demo
```

## 1. Start the demonstration

```sh
python3.11 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt && pip install -e .
python demo/start_demo.py
```

The script prints when the API is ready. It writes the demo customer's key to `demo/out/api_key.txt`,
readable by its owner only. It keeps running until you press Ctrl+C.

## 2. Customer set-up (run in a second terminal)

```sh
cd client
python setup.py --api-key "$(cat ../demo/out/api_key.txt)" --base-url http://127.0.0.1:8080
```

The script saves the key to `~/.quotes-client/config.json` with owner-only permissions, runs nine checks, and
exits with code 0 only if all of them pass. See `client/README.md`.

## 3. Tests, both ways

Server side (starts its own database, Redis and Vault stub; takes about 90 seconds):

```sh
pytest tests -q
```

Client side, offline (no service needed):

```sh
cd client && PYTHONPATH=. pytest tests/test_client_offline.py -q
```

Client side, live (needs the demonstration running):

```sh
cd client
QUOTES_API_KEY="$(cat ../demo/out/api_key.txt)" QUOTES_BASE_URL=http://127.0.0.1:8080 PYTHONPATH=. pytest tests -q
```

## What is real and what is a stand-in

- The service, its database, its rate limits, its quotas, its billing ledger, its abuse rules, its usage
  updates and the client are real code, tested as described in the test files.
- Vault is a stand-in. `quotes_api.vault_stub` implements the Vault endpoints the service uses, so the service
  reads its secrets through the same calls it would make to HashiCorp Vault. It was not tested against a
  HashiCorp Vault server, because one could not be installed in the environment where this package was built.
- `docker-compose.yml` and the `Dockerfile` are written, but Docker was not available to run them. Treat them
  as unverified until someone runs `docker compose up`.

`LIMITATIONS.md` lists what is not built and how the system can still fail.

## One-command deployment (AWS, free-tier test)

```sh
cp Terraform/terraform.tfvars.example Terraform/terraform.tfvars    # edit it once
SSH_KEY=~/.ssh/your-key.pem ./deploy.sh                             # creates three nodes and deploys
./destroy.sh                                                        # removes everything
```

`deploy.sh` prints the website address and the dashboard address, and writes the address to
`mentor/website.json` for the mentor set-up.

## Operator dashboard

Open `<website>/admin/dashboard` and paste the operator credential. The dashboard shows the live keys,
how many keys each customer holds, when each key expires, and this month's usage. It can create a key,
or delete one. When you delete a key you choose whether to replace it: the old key keeps working for 15
minutes while the customer's client creates the new key itself, and no one has to copy anything.

Demonstration customers (`[demo]`) are created when the service starts, 100 by default in development.
Their keys are generated and then discarded, so nobody holds them. The production configuration refuses to
create them.

## Mentor set-up

A mentor runs `python3 mentor/setup_mentor.py` after cloning the repository. See `mentor/README.md`.

## Run it on this computer

Needs Docker, and Python 3.11 in a virtual environment.

```sh
./start-local.sh          # PostgreSQL and Redis in Docker, then the API and a demo customer
```

Tests (the server tests need PostgreSQL and Redis running, as above):

```sh
docker compose -f docker-compose.dev.yml up -d --wait
pytest tests -q
cd client && PYTHONPATH=. pytest tests/test_client_offline.py -q
```

## Deploy to AWS (no questions asked)

Needs the AWS CLI logged in (`aws configure`), Terraform, ssh, rsync, curl and python3.

```sh
./deploy.sh          # finds your address, creates the key pair, builds the three nodes, deploys
./destroy.sh         # removes everything (asks once; use ./destroy.sh --yes to skip the question)
```

Optional settings, as environment variables: `AWS_REGION`, `ALERT_EMAIL` (cost alert), `INSTANCE_TYPE`,
`QUOTES_KEY_NAME`. The deploy writes `mentor/website.json` with the website address.

## Command line: developer and admin modes

```sh
# developer mode: the key you were given
python3 client/quotes_cli.py dev setup --api-key qk_...   # saves the key and runs the nine checks
python3 client/quotes_cli.py dev status                   # is the key accepted, and when does it expire
python3 client/quotes_cli.py dev quote                    # one billable quote
python3 client/quotes_cli.py dev usage                    # calls, remaining, amount in paise
python3 client/quotes_cli.py dev rotate                   # replace the key now

# admin mode: the operator credential (qop_...), set as QUOTES_ADMIN_CREDENTIAL
python3 client/quotes_cli.py admin summary
python3 client/quotes_cli.py admin customers
python3 client/quotes_cli.py admin create-key ORG_ID --label NAME --ttl 1h     # 1h, 1d, 30d or none
python3 client/quotes_cli.py admin delete-key KEY_ID --replace                 # old key works 15 minutes
python3 client/quotes_cli.py admin delete-key KEY_ID --revoke                  # stops now
```

The website address comes from `QUOTES_WEBSITE_URL` or `mentor/website.json`. Nothing is asked
interactively: a command either runs or prints what is missing.

## HashiCorp Vault

The service can use a real HashiCorp Vault. See `docs/HASHICORP_VAULT.md`. The default demo uses a development stub,
on port 18200, so it does not clash with a Vault container on port 8200.
