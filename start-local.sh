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

echo "== starting PostgreSQL and Redis in Docker"
docker compose -f docker-compose.dev.yml up -d --wait

echo "== starting the service (Ctrl+C stops it)"
export QUOTES_WEBSITE_URL="http://127.0.0.1:8080"
python3 demo/start_demo.py
