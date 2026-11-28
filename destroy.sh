#!/usr/bin/env bash
# Remove the AWS nodes and everything Terraform created for them.
#   ./destroy.sh          asks once, before deleting anything
#   ./destroy.sh --yes    deletes without asking
set -euo pipefail

cd "$(dirname "${BASH_SOURCE[0]}")"
if [ ! -f Terraform/terraform.tfstate ] && [ ! -d Terraform/.terraform ]; then
  echo "Nothing to destroy: no Terraform state was found."
  exit 0
fi

if [ "${1:-}" != "--yes" ]; then
  echo "This removes the three nodes and their security groups. Their data is lost."
  read -r -p "Type 'destroy' to continue: " answer
  if [ "$answer" != "destroy" ]; then
    echo "Cancelled."
    exit 1
  fi
fi

(cd Terraform && terraform destroy -input=false -auto-approve -no-color)
rm -f mentor/website.json
echo "Destroyed. Check the Billing console to confirm nothing is still running."
