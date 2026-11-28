#!/usr/bin/env bash
# Create the AWS nodes and deploy the quotes stack. It asks nothing.
#
#   ./deploy.sh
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
cat > Terraform/terraform.tfvars <<TFVARS
region        = "$REGION"
instance_type = "$INSTANCE_TYPE"
key_name      = "$KEY_NAME"
my_ip_cidr    = "$MY_IP/32"
alert_email   = "$ALERT_EMAIL"
TFVARS

log "creating the three nodes (Terraform)"
(cd Terraform && terraform init -input=false -no-color && terraform apply -input=false -auto-approve -no-color)

log "deploying the stack to the nodes"
SSH_KEY="$KEY_FILE" ./deploy/deploy.sh

log "recording the website address for the command line and the mentor set-up"
URL="$(cd Terraform && terraform output -raw website_url)"
python3 -c 'import json,sys; open("mentor/website.json","w").write(json.dumps({"website_url": sys.argv[1]}, indent=2)+"\n")' "$URL"

cat <<DONE

Deployed.
  Website:     $URL
  Dashboard:   $URL/admin/dashboard
  Command line (admin):      python3 client/quotes_cli.py admin summary
  Command line (developer):  python3 client/quotes_cli.py dev status
To remove everything later: ./destroy.sh
DONE
