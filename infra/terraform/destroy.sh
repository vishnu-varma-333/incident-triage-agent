#!/usr/bin/env bash
# Tear down everything this configuration created. Irreversible.
# Needs AWS credentials, the aws CLI and the same tfvars used to apply.
set -euo pipefail
cd "$(dirname "$0")"

# The bucket is emptied in full, so a partial destroy would still delete every snapshot.
for argument in "$@"; do
  case "$argument" in
    -var=* | -var-file=*) ;;
    *) echo "Only -var=... and -var-file=... are accepted, not: $argument" >&2; exit 2 ;;
  esac
done

terraform init -input=false >/dev/null
bucket="$(terraform output -raw snapshot_bucket 2>/dev/null || true)"
region="$(terraform output -raw region 2>/dev/null || true)"

# Show exactly what goes before anything is touched.
terraform plan -destroy -input=false "$@"

echo
echo "This PERMANENTLY deletes everything listed above, including:"
echo "  - the RDS database (no final snapshot unless db_skip_final_snapshot=false)"
echo "  - every evidence snapshot in ${bucket:-the snapshot bucket (none in state)}"
echo "  - the secrets (no recovery window), container images and logs"
read -r -p "Type 'destroy' to continue: " answer
[[ "$answer" == "destroy" ]] || { echo "Aborted. Nothing was changed."; exit 1; }

# A non-empty bucket cannot be deleted.
if [[ "$bucket" =~ ^[a-z0-9.-]+$ && -n "$region" ]]; then
  aws s3 rm "s3://${bucket}" --recursive --region "$region"
fi

terraform destroy -input=false -auto-approve "$@"

echo "Done. Check the console for leftovers: ECS task definition revisions (free) and any"
echo "RDS snapshots you chose to keep (billed)."
