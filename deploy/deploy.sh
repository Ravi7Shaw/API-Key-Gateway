#!/usr/bin/env bash
# Deploy the quotes stack to the three nodes that Terraform created.
#
# Usage (from the repository root, after `terraform apply` in Terraform):
#   SSH_KEY=~/.ssh/quotes-test.pem ./deploy/deploy.sh   (the root deploy.sh sets this for you)
#
# The default secrets are development placeholders for a one-hour test. Do not use them for customers.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/quotes-test.pem}"
SSH_USER="${SSH_USER:-ubuntu}"
: "${VAULT_SECRET_ID:?run ./deploy.sh first: it creates the cloud secrets}"
: "${SEED_PEPPER_1:?run ./deploy.sh first: it creates the cloud secrets}"
: "${SEED_PEPPER_2:?run ./deploy.sh first: it creates the cloud secrets}"
# sha256 of "qop_dev-operator-not-for-production"
RABBITMQ_USER="${RABBITMQ_USER:-quotes}"
: "${RABBITMQ_PASS:?run ./deploy.sh first: it creates the cloud secrets}"
USAGE_TRANSPORT="${USAGE_TRANSPORT:-direct}"
: "${SEED_OPERATOR_DIGEST:?run ./deploy.sh first: it creates the cloud secrets}"

OUT="$(cd "$ROOT/Terraform" && terraform output -json nodes)"
field() {
  python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]][sys.argv[2]])' "$1" "$2" <<<"$OUT"
}
DATA_PUB="$(field data public_ip)";     DATA_PRIV="$(field data private_ip)"
VAULT_PUB="$(field vault public_ip)";   VAULT_PRIV="$(field vault private_ip)"
BACK_PUB="$(field backend public_ip)"

SSH_OPTS=(-i "$SSH_KEY" -o StrictHostKeyChecking=accept-new -o ConnectTimeout=10)
wait_for_ssh() {
  local host="$1"
  for _ in $(seq 1 60); do
    if ssh "${SSH_OPTS[@]}" "$SSH_USER@$host" true 2>/dev/null; then return 0; fi
    sleep 5
  done
  echo "Could not reach $host over SSH." >&2
  exit 1
}
run_on() {
  # SSH exits with 255 only when the connection itself fails, for example while a new machine is still booting.
  # Those failures are retried. Any other failure is a real error and stops the deploy at once.
  local host="$1"; shift
  local attempt rc
  for attempt in 1 2 3 4 5; do
    rc=0
    ssh "${SSH_OPTS[@]}" "$SSH_USER@$host" "$@" || rc=$?
    if [ "$rc" -ne 255 ]; then return "$rc"; fi
    echo "connection to $host dropped (attempt $attempt of 5); trying again in 15 seconds" >&2
    sleep 15
  done
  echo "could not reach $host over SSH" >&2
  return 255
}
sync_to() {
  # A new machine can drop a connection while it finishes booting, so retry before giving up.
  for attempt in 1 2 3 4 5; do
    if rsync -az --delete -e "ssh ${SSH_OPTS[*]}" --exclude-from "$ROOT/deploy/rsync-exclude.txt" \
      "$ROOT/" "$SSH_USER@$1:quotes/"; then
      return 0
    fi
    echo "copy to $1 was interrupted (attempt $attempt of 5); trying again in 15 seconds"
    sleep 15
  done
  echo "could not copy the project to $1" >&2
  exit 1
}

# Environment files are written before the copy, so each node receives its own addresses.
umask 077
printf 'VAULT_SECRET_ID=%s\n' "$VAULT_SECRET_ID" > "$ROOT/deploy/node-vault/.env"
cat > "$ROOT/deploy/node-data/.env" <<ENV
RABBITMQ_USER=$RABBITMQ_USER
RABBITMQ_PASS=$RABBITMQ_PASS
ENV
cat > "$ROOT/deploy/node-backend/.env" <<ENV
DATA_HOST=$DATA_PRIV
VAULT_URL=http://$VAULT_PRIV:8200
VAULT_SECRET_ID=$VAULT_SECRET_ID
SEED_PEPPER_1=$SEED_PEPPER_1
SEED_PEPPER_2=$SEED_PEPPER_2
SEED_OPERATOR_DIGEST=$SEED_OPERATOR_DIGEST
RABBITMQ_USER=$RABBITMQ_USER
RABBITMQ_PASS=$RABBITMQ_PASS
USAGE_TRANSPORT=$USAGE_TRANSPORT
ENV

echo "1/4 waiting for the nodes to finish their first boot, then copying the project"
for host in "$DATA_PUB" "$VAULT_PUB" "$BACK_PUB"; do
  wait_for_ssh "$host"
  run_on "$host" "cloud-init status --wait >/dev/null 2>&1 || true; mkdir -p quotes"
  sync_to "$host"
done

echo "2/4 data node: PostgreSQL and Redis"
run_on "$DATA_PUB" "cd quotes && docker compose -f deploy/node-data/docker-compose.yml up -d"

echo "3/4 Vault node: development Vault stub"
run_on "$VAULT_PUB" "cd quotes && docker compose -f deploy/node-vault/docker-compose.yml up -d --build"

echo "4/4 backend node: seeding, migrations, three API containers and nginx"
run_on "$BACK_PUB" "cd quotes && docker compose -f deploy/node-backend/docker-compose.yml up -d --build"

echo "checking the API on http://$BACK_PUB:8080"
for _ in $(seq 1 60); do
  if curl -sf "http://$BACK_PUB:8080/readyz" >/dev/null; then
    echo "ready: http://$BACK_PUB:8080"
    exit 0
  fi
  sleep 5
done
echo "the API did not become ready. Run: ssh -i $SSH_KEY $SSH_USER@$BACK_PUB 'cd quotes && docker compose -f deploy/node-backend/docker-compose.yml logs --tail=80'" >&2
exit 1
