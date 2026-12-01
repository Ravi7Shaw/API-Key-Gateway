#!/usr/bin/env bash
# Run the whole service on this computer. PostgreSQL and Redis run in Docker. The API and a demo customer
# run from your Python environment. It asks nothing.
#
#   ./start-local.sh
#
# When it says the API is ready, open http://127.0.0.1:8080/admin/dashboard, or use the command line:
#   python3 client/quotes_cli.py admin summary
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
command -v docker >/dev/null 2>&1 || { echo "error: Docker is not installed or not running." >&2; exit 1; }
command -v python3 >/dev/null 2>&1 || { echo "error: python3 is not installed." >&2; exit 1; }

cleanup() {
  # Runs when the script ends for any reason, including Ctrl+C and a closed terminal.
  # Stops the PostgreSQL and Redis containers this script starts. It keeps their data, and leaves the
  # RabbitMQ and Vault containers alone, because you start those yourself.
  echo ""
  echo "== stopping the PostgreSQL and Redis containers"
  docker compose -f docker-compose.dev.yml stop >/dev/null 2>&1 || true
}
trap cleanup EXIT INT TERM HUP

echo "== starting PostgreSQL and Redis in Docker"
docker compose -f docker-compose.dev.yml up -d --wait

if [ "${QUOTES_SECRETS:-stub}" = "hashicorp" ]; then
  echo "== configuring the HashiCorp Vault container"
  : "${VAULT_TOKEN:?Set VAULT_TOKEN to the Vault root token: export VAULT_TOKEN=\$(docker logs vault 2>&1 | grep 'Root Token' | awk '{print \$3}')}"
  export VAULT_ADDR="${VAULT_ADDR:-http://127.0.0.1:8200}"
  python3 scripts/vault_bootstrap.py
fi

echo "== starting the service (Ctrl+C stops it)"
echo "   request log: demo/out/api.log    follow it with: tail -f demo/out/api.log"
echo "   metrics:     curl -H \"X-Admin-Token: \$(cat demo/out/operator_token.txt)\" http://127.0.0.1:8080/metrics"
export QUOTES_WEBSITE_URL="http://127.0.0.1:8080"
python3 demo/start_demo.py
