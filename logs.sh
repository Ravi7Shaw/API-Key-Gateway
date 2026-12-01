#!/usr/bin/env bash
# Show the logs of the cloud nodes from this terminal, over SSH. Each line is labelled with its node.
#
#   ./logs.sh                  the last 50 lines from every node, then stop
#   ./logs.sh backend          only the API node
#   ./logs.sh data --tail 200  more lines
#   ./logs.sh all -f           keep following every node (Ctrl+C stops)
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
WHICH="${1:-all}"
if [ $# -gt 0 ]; then shift; fi
FOLLOW=""
TAIL=50
while [ $# -gt 0 ]; do
  case "$1" in
    -f|--follow) FOLLOW="-f" ;;
    --tail) TAIL="$2"; shift ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

case "$WHICH" in
  backend|data|vault) ROLES=("$WHICH") ;;
  all) ROLES=(backend data vault) ;;
  *) echo "usage: ./logs.sh [backend|data|vault|all] [--tail N] [-f]" >&2; exit 2 ;;
esac

KEY="${SSH_KEY:-$HOME/.ssh/quotes-test.pem}"
NODES="$(cd Terraform && terraform output -json nodes)"
address() {
  python3 -c 'import json, sys; print(json.load(sys.stdin)[sys.argv[1]]["public_ip"])' "$1" <<<"$NODES"
}
compose_file() {
  case "$1" in
    backend) echo "deploy/node-backend/docker-compose.yml" ;;
    data) echo "deploy/node-data/docker-compose.yml" ;;
    vault) echo "deploy/node-vault/docker-compose.yml" ;;
  esac
}

# Stop every background SSH session when this script is stopped.
trap 'kill 0' INT TERM
for role in "${ROLES[@]}"; do
  host="$(address "$role")"
  file="$(compose_file "$role")"
  ssh -i "$KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 "ubuntu@$host" \
    "cd quotes && docker compose -f $file logs --no-color --timestamps --tail $TAIL $FOLLOW" 2>&1 \
    | sed -u "s/^/[$role] /" &
done
wait
