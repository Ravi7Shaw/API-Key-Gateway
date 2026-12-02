#!/usr/bin/env bash
# Start the whole local system with one command:
#   PostgreSQL and Redis (Docker Compose), RabbitMQ and HashiCorp Vault (Docker containers), then the API.
#
#   ./start-local.sh                       everything, with HashiCorp Vault (the default)
#   QUOTES_SECRETS=stub ./start-local.sh   use the built-in stub instead of Vault
#
# Ctrl+C stops the API and every container this script started.
# Development only: Vault runs in development mode with a fixed root token. This is not a production setup.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

command -v docker >/dev/null 2>&1 || { echo "error: Docker is not installed or not running." >&2; exit 1; }
PY="python3"
if [ -x .venv/bin/python ]; then PY=".venv/bin/python"; fi   # the project's environment, which has the packages

SECRETS="${QUOTES_SECRETS:-hashicorp}"
VAULT_DEV_TOKEN="${VAULT_DEV_TOKEN:-quotes-dev-root}"         # fixed, so it never changes between restarts
export VAULT_ADDR="${VAULT_ADDR:-http://127.0.0.1:8200}"

cleanup() {
  echo
  echo "== stopping the containers started by this script"
  docker stop rmq vault >/dev/null 2>&1 || true
  docker compose -f docker-compose.dev.yml stop >/dev/null 2>&1 || true
  echo "   done"
}
trap cleanup EXIT INT TERM HUP

container_exists() { docker ps -a --format '{{.Names}}' | grep -x "$1" >/dev/null; }

vault_accepts() {
  [ "$(curl -s -o /dev/null -w '%{http_code}' -H "X-Vault-Token: $VAULT_DEV_TOKEN" "$VAULT_ADDR/v1/auth/token/lookup-self" || true)" = "200" ]
}

echo "== starting PostgreSQL and Redis"
docker compose -f docker-compose.dev.yml up -d --wait

echo "== starting RabbitMQ"
if container_exists rmq; then
  docker start rmq >/dev/null
else
  docker run -d --name rmq -p 5672:5672 -p 15672:15672 rabbitmq:3-management >/dev/null
fi
echo "   rabbitmq is running (management page: http://localhost:15672, user guest, password guest)"

if [ "$SECRETS" = "hashicorp" ]; then
  echo "== starting HashiCorp Vault (development server)"
  if ! vault_accepts; then
    docker rm -f vault >/dev/null 2>&1 || true
    docker run -d --name vault --cap-add=IPC_LOCK -e "VAULT_DEV_ROOT_TOKEN_ID=$VAULT_DEV_TOKEN" \
      -p 8200:8200 hashicorp/vault >/dev/null
    for _ in $(seq 1 30); do
      if vault_accepts; then break; fi
      sleep 1
    done
  fi
  if ! vault_accepts; then
    echo "error: Vault did not start with the development token. Check: docker logs vault" >&2
    exit 1
  fi
  docker network connect quotes-api_default vault >/dev/null 2>&1 || true   # lets Vault reach PostgreSQL
  echo "== configuring Vault for the quotes API"
  export VAULT_TOKEN="$VAULT_DEV_TOKEN"
  export DB_NAME="${DB_NAME:-quotes_demo}"
  export DB_HOST="${DB_HOST:-quotes-api-postgres-1}"
  "$PY" scripts/vault_bootstrap.py
  export QUOTES_SECRETS=hashicorp
else
  echo "== using the built-in development stub (Vault skipped)"
  export QUOTES_SECRETS=stub
fi

echo "== starting the service (Ctrl+C stops it and the containers)"
"$PY" demo/start_demo.py
