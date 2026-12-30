#!/usr/bin/env bash
# One-time Google Cloud setup for Kandidly (docs/deploy-gcp.md). Safe to re-run:
# existing resources are kept. Needs `gcloud auth login` and `gh auth login`.
#
#   PROJECT_ID=my-project infra/gcp/setup.sh
set -euo pipefail

: "${PROJECT_ID:?set PROJECT_ID}"
REPO="${REPO:-iamvishalkhare/kandidly}"
ZONE="${ZONE:-asia-south1-a}"
REGION="${ZONE%-*}"
VM="${VM:-kandidly-prod}"
MACHINE="${MACHINE:-e2-standard-2}"
DISK_GB="${DISK_GB:-40}"
NET=kandidly
SA="github-deploy@$PROJECT_ID.iam.gserviceaccount.com"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

g() { gcloud --project "$PROJECT_ID" --quiet "$@"; }
have() { g "$@" >/dev/null 2>&1; }
log() { printf '\n== %s ==\n' "$*"; }

log "APIs"
g services enable compute.googleapis.com iap.googleapis.com oslogin.googleapis.com \
  iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com cloudresourcemanager.googleapis.com

log "network: public 80/443, SSH only through Google's IAP proxy"
have compute networks describe $NET || g compute networks create $NET --subnet-mode=auto
have compute firewall-rules describe $NET-web || g compute firewall-rules create $NET-web \
  --network=$NET --allow=tcp:80,tcp:443 --source-ranges=0.0.0.0/0 --target-tags=kandidly
have compute firewall-rules describe $NET-iap-ssh || g compute firewall-rules create $NET-iap-ssh \
  --network=$NET --allow=tcp:22 --source-ranges=35.235.240.0/20 --target-tags=kandidly

log "static IP"
have compute addresses describe $NET-ip --region="$REGION" || g compute addresses create $NET-ip --region="$REGION"
IP="$(g compute addresses describe $NET-ip --region="$REGION" --format='value(address)')"

log "daily disk snapshots, kept 7 days"
have compute resource-policies describe $NET-daily --region="$REGION" || g compute resource-policies create snapshot-schedule $NET-daily \
  --region="$REGION" --daily-schedule --start-time=20:00 --max-retention-days=7 --on-source-disk-delete=keep-auto-snapshots

log "VM"
if ! have compute instances describe "$VM" --zone="$ZONE"; then
  # No service account: nothing on the box can reach the rest of the project.
  g compute instances create "$VM" --zone="$ZONE" --machine-type="$MACHINE" \
    --image-family=ubuntu-2404-lts-amd64 --image-project=ubuntu-os-cloud \
    --boot-disk-size="${DISK_GB}GB" --boot-disk-type=pd-balanced --no-boot-disk-auto-delete \
    --network=$NET --address="$IP" --tags=kandidly --no-service-account --no-scopes \
    --shielded-secure-boot --deletion-protection --metadata=enable-oslogin=TRUE \
    --metadata-from-file=startup-script="$HERE/startup.sh"
  g compute disks add-resource-policies "$VM" --zone="$ZONE" --resource-policies=$NET-daily
fi

log "GitHub deploy identity (no stored keys: GitHub's own token is exchanged)"
have iam service-accounts describe "$SA" || g iam service-accounts create github-deploy --display-name="GitHub Actions deploy"
have iam workload-identity-pools describe github --location=global || g iam workload-identity-pools create github --location=global
# Only jobs of this repo that run in its `production` environment may sign in.
have iam workload-identity-pools providers describe kandidly --location=global --workload-identity-pool=github ||
  g iam workload-identity-pools providers create-oidc kandidly --location=global --workload-identity-pool=github \
    --issuer-uri=https://token.actions.githubusercontent.com \
    --attribute-mapping="google.subject=assertion.sub" \
    --attribute-condition="assertion.sub=='repo:$REPO:environment:production'"
NUM="$(g projects describe "$PROJECT_ID" --format='value(projectNumber)')"
POOL="projects/$NUM/locations/global/workloadIdentityPools/github"
g iam service-accounts add-iam-policy-binding "$SA" --role=roles/iam.workloadIdentityUser \
  --member="principal://iam.googleapis.com/$POOL/subject/repo:$REPO:environment:production" >/dev/null
for role in roles/compute.viewer roles/compute.osAdminLogin roles/iap.tunnelResourceAccessor; do
  g projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$SA" --role=$role --condition=None >/dev/null
done

log "GitHub settings"
gh variable set GCP_PROJECT_ID -R "$REPO" --env production -b "$PROJECT_ID"
gh variable set GCP_ZONE -R "$REPO" --env production -b "$ZONE"
gh variable set GCP_VM -R "$REPO" --env production -b "$VM"
gh variable set GCP_DEPLOY_SA -R "$REPO" --env production -b "$SA"
gh variable set GCP_WIF_PROVIDER -R "$REPO" --env production -b "$POOL/providers/kandidly"

log "done — point DOMAIN, api.DOMAIN and files.DOMAIN at $IP"
