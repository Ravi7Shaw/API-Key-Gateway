#!/usr/bin/env bash
# Create the AWS nodes and deploy the quotes stack. It asks nothing.
#
#   ./deploy.sh
#   EXTRA_CIDRS=203.0.113.5/32 ./deploy.sh      # also open the website to a mentor
#
# Needs: AWS CLI logged in (aws configure), Terraform, ssh, rsync, curl and python3.
# Optional settings, as environment variables:
#   AWS_REGION       region to use (default: the one set in `aws configure`, else ap-south-1)
#   ALERT_EMAIL      address for the cost alert (default: no alert)
#   INSTANCE_TYPE    instance type (default: t3.micro, free-tier eligible)
#   QUOTES_KEY_NAME  name of the SSH key pair in AWS (default: quotes-test)
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
log() { printf '\n== %s\n' "$*"; }
fail() { printf 'error: %s\n' "$*" >&2; exit 1; }

for tool in aws terraform ssh rsync curl python3; do
  command -v "$tool" >/dev/null 2>&1 || fail "$tool is not installed. Install it, then run ./deploy.sh again."
done

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-$(aws configure get region 2>/dev/null || true)}}"
REGION="${REGION:-ap-south-1}"
export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
KEY_NAME="${QUOTES_KEY_NAME:-quotes-test}"
KEY_FILE="$HOME/.ssh/$KEY_NAME.pem"
ALERT_EMAIL="${ALERT_EMAIL:-}"
INSTANCE_TYPE="${INSTANCE_TYPE:-t3.micro}"

log "checking AWS access (region $REGION)"
aws sts get-caller-identity --query Account --output text >/dev/null 2>&1 \
  || fail "the AWS CLI is not logged in. Run: aws configure"

log "finding your public address"
MY_IP="$(curl -fsS --max-time 10 https://checkip.amazonaws.com | tr -d ' \n' || true)"
[[ "$MY_IP" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || fail "could not find your public address (checkip.amazonaws.com)."
echo "your address: $MY_IP (SSH and the website are open to this address only)"

log "making sure the SSH key pair exists"
mkdir -p "$HOME/.ssh" && chmod 700 "$HOME/.ssh"
if aws ec2 describe-key-pairs --key-names "$KEY_NAME" >/dev/null 2>&1; then
  if [ ! -f "$KEY_FILE" ]; then
    echo "the key pair $KEY_NAME exists in AWS but $KEY_FILE is missing, so it is recreated."
    aws ec2 delete-key-pair --key-name "$KEY_NAME"
    aws ec2 create-key-pair --key-name "$KEY_NAME" --query KeyMaterial --output text > "$KEY_FILE"
  fi
else
  aws ec2 create-key-pair --key-name "$KEY_NAME" --query KeyMaterial --output text > "$KEY_FILE"
  echo "created the key pair $KEY_NAME, saved to $KEY_FILE"
fi
chmod 600 "$KEY_FILE"

log "writing the Terraform settings"
EXTRA_CIDRS="${EXTRA_CIDRS:-}"
EXTRA_TF="$(python3 - "$EXTRA_CIDRS" <<'PY'
import ipaddress, json, sys
items = [c.strip() for c in sys.argv[1].split(",") if c.strip()]
for item in items:
    try:
        ipaddress.ip_network(item, strict=False)
    except ValueError:
        sys.exit(f"error: '{item}' is not an IP address or a CIDR range such as 203.0.113.5/32")
print(json.dumps(items))
PY
)" || exit 1
if [ -n "$EXTRA_CIDRS" ]; then echo "website also open to: $EXTRA_TF"; fi

cat > Terraform/terraform.tfvars <<TFVARS
region        = "$REGION"
instance_type = "$INSTANCE_TYPE"
key_name      = "$KEY_NAME"
my_ip_cidr    = "$MY_IP/32"
alert_email   = "$ALERT_EMAIL"
extra_cidrs   = $EXTRA_TF
TFVARS

log "creating the three nodes (Terraform)"
(cd Terraform && terraform init -input=false -no-color && terraform apply -input=false -auto-approve -no-color)

log "making the cloud secrets (kept between deploys, so existing data keeps working)"
mkdir -p demo/out && chmod 700 demo/out
SECRETS="demo/out/cloud_secrets.env"
python3 - "$SECRETS" <<'PY'
import hashlib, os, secrets, sys
path = sys.argv[1]
values: dict[str, str] = {}
if os.path.exists(path):
    with open(path, encoding="utf-8") as handle:
        values = {k: v.strip() for k, v in (line.split("=", 1) for line in handle if "=" in line)}
values.setdefault("OPERATOR_TOKEN", "qop_" + secrets.token_urlsafe(24))
values["OPERATOR_DIGEST"] = hashlib.sha256(values["OPERATOR_TOKEN"].encode("utf-8")).hexdigest()
for key, size in (("VAULT_SECRET_ID", 24), ("SEED_PEPPER_1", 32), ("SEED_PEPPER_2", 32), ("RABBITMQ_PASS", 24)):
    values.setdefault(key, secrets.token_urlsafe(size))
fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as handle:
    handle.write("".join(f"{key}={value}\n" for key, value in values.items()))
PY
set -a
# shellcheck disable=SC1090
. "$SECRETS"
set +a
export VAULT_SECRET_ID SEED_PEPPER_1 SEED_PEPPER_2 RABBITMQ_PASS
export SEED_OPERATOR_DIGEST="$OPERATOR_DIGEST"
(umask 077 && printf '%s\n' "$OPERATOR_TOKEN" > demo/out/cloud_operator.txt)

log "deploying the stack to the nodes"
SSH_KEY="$KEY_FILE" ./deploy/deploy.sh

log "recording the website address for the command line and the mentor set-up"
URL="$(cd Terraform && terraform output -raw website_url)"
python3 -c 'import json,sys; open("mentor/website.json","w").write(json.dumps({"website_url": sys.argv[1]}, indent=2)+"\n")' "$URL"

cat <<DONE

Deployed.
  Website:     $URL
  Dashboard:   $URL/admin/dashboard
  Operator credential:       saved to demo/out/cloud_operator.txt (keep it private)
  Command line (admin):      export QUOTES_ADMIN_CREDENTIAL="\$(cat demo/out/cloud_operator.txt)"; python3 client/quotes_cli.py admin summary
  Command line (developer):  python3 client/quotes_cli.py dev status
To remove everything later: ./destroy.sh
DONE
