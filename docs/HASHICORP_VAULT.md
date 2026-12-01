# Using a real HashiCorp Vault

The service keeps its secrets in Vault (design 5.5): the pepper versions, the operator entries, and short-lived
database users. By default the local demo uses a development stub, so that tests run without a Vault. This page
explains how to use a real HashiCorp Vault instead.

## What you need

- A running Vault. For a local test, the development container is enough:

  ```sh
  docker run -d --name vault --cap-add=IPC_LOCK -p 8200:8200 hashicorp/vault
  ```

  Development mode keeps everything in memory. Restarting the container erases the configuration, so run the
  bootstrap again after a restart. Development mode is not safe for real secrets.

- The root token, which the container prints when it starts:

  ```sh
  export VAULT_TOKEN=$(docker logs vault 2>&1 | grep "Root Token" | awk '{print $3}')
  ```

- PostgreSQL reachable from the Vault container. Vault makes the database users, so it must connect to the
  database itself. From Docker Desktop, `host.docker.internal` reaches the host. On Linux, the Vault container
  needs `--add-host=host.docker.internal:host-gateway`, and PostgreSQL must listen on an address the container
  can reach. This has not been tested in this environment.

## Configure Vault

```sh
export VAULT_ADDR=http://127.0.0.1:8200
python3 scripts/vault_bootstrap.py
```

The script:

1. mounts a KV version 2 store at `kv/`;
2. enables AppRole, and creates the policy `quotes-api` and the role `quotes-api`, which can read the secrets it
   needs and nothing else;
3. enables the database engine, with the roles `quotes-api` (serving: no update or delete on the usage ledger)
   and `quotes-api-migrator` (migrations);
4. creates the pepper versions and one operator credential, if this machine does not hold one yet;
5. writes the AppRole login to `demo/out/vault.env`, owner-only.

Run it again whenever you like. It changes nothing that already exists.

## Run the service on it

```sh
QUOTES_SECRETS=hashicorp ./start-local.sh
```

The start script runs the bootstrap, then starts the service without the stub. Without `QUOTES_SECRETS=hashicorp`,
the demo is unchanged and uses the stub.

## Test against it

```sh
export QUOTES_TEST_HASHICORP_ADDR=http://127.0.0.1:8200
export QUOTES_TEST_HASHICORP_TOKEN=$VAULT_TOKEN
pytest tests/test_vault_hashicorp.py -v -rs
```

The test runs the bootstrap twice, checks that the second run changes nothing, logs in with the AppRole, reads
the pepper, and issues a database user.

## Settings

`DB_NAME` (default `quotes_demo`), `DB_HOST` (default `host.docker.internal`), `DB_PORT` (default `5432`),
`DB_ADMIN_USER` and `DB_ADMIN_PASSWORD` (default `quotes`, the development database user).
