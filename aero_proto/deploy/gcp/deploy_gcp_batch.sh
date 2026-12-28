#!/usr/bin/env bash
# Deploy TheMeteo Aero 4x/day AROME batch job on Google Cloud Run Jobs + PRIVATE GCS + Cloud Scheduler.
# Requires billing & enabled APIs:
#   run.googleapis.com, cloudbuild.googleapis.com, artifactregistry.googleapis.com,
#   cloudscheduler.googleapis.com, storage.googleapis.com
set -euo pipefail

PROJECT_ID="${PROJECT_ID:-project-779c395f-5c33-4cbc-a31}"
PROJECT_NUMBER="${PROJECT_NUMBER:-723485906637}"
REGION="${REGION:-europe-west1}"
BUCKET_NAME="${BUCKET_NAME:-themeteo-aero-${PROJECT_NUMBER}}"
GCS_PREFIX="${GCS_PREFIX:-aero}"
AR_REPO="${AR_REPO:-themeteo-aero}"
JOB_NAME="${JOB_NAME:-themeteo-aero-batch}"
SCHEDULER_NAME="${SCHEDULER_NAME:-themeteo-aero-4x-daily}"
SA_NAME="${SA_NAME:-themeteo-aero-runner}"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
GATEWAY_READER_SA="${GATEWAY_READER_SA:-worker-gcs-reader@${PROJECT_ID}.iam.gserviceaccount.com}"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${JOB_NAME}:latest"

# Pass --billing-project automatically when running under token auth
BILLING_ARGS=()
if [[ -n "${CLOUDSDK_AUTH_ACCESS_TOKEN:-}${CLOUDSDK_AUTH_ACCESS_TOKEN_FILE:-}" ]]; then
  BILLING_ARGS=(--billing-project="${PROJECT_ID}")
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROTO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

echo "=== TheMeteo Aero GCP Batch Deploy (PRIVATE GCS + Gateway Worker) ==="
echo "  Project   : ${PROJECT_ID} (${PROJECT_NUMBER})"
echo "  Region    : ${REGION}"
echo "  Bucket    : gs://${BUCKET_NAME}/${GCS_PREFIX} (private, PAP enforced)"
echo "  Reader SA : ${GATEWAY_READER_SA}"
echo "  Job       : ${JOB_NAME}"
echo "  Image     : ${IMAGE}"
echo ""

# 1. Create Artifact Registry repo (idempotent)
if ! gcloud artifacts repositories describe "${AR_REPO}" \
  --location="${REGION}" --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet >/dev/null 2>&1; then
  gcloud artifacts repositories create "${AR_REPO}" \
    --repository-format=docker \
    --location="${REGION}" \
    --description="Images batch TheMeteo Aero" \
    --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet
fi

# 2. Build & push batch container via Cloud Build
CLOUDSDK_CORE_INTERACTIVE_UX_STYLE=OFF gcloud builds submit "${PROTO_ROOT}" \
  --config="${SCRIPT_DIR}/cloudbuild.yaml" \
  --substitutions="_IMAGE=${IMAGE}" \
  --region="${REGION}" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet

# 3. Create strictly PRIVATE GCS bucket + CORS for browser HTTP Range 206 requests (idempotent)
if ! gcloud storage buckets describe "gs://${BUCKET_NAME}" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet >/dev/null 2>&1; then
  gcloud storage buckets create "gs://${BUCKET_NAME}" \
    --location="${REGION}" \
    --uniform-bucket-level-access \
    --public-access-prevention \
    --default-storage-class=STANDARD \
    --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet
fi

gcloud storage buckets update "gs://${BUCKET_NAME}" \
  --public-access-prevention \
  --cors-file="${SCRIPT_DIR}/cors.json" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet

# 4. Dedicated least-privilege Service Account for batch runner + scheduler
if ! gcloud iam service-accounts describe "${SA_EMAIL}" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet >/dev/null 2>&1; then
  gcloud iam service-accounts create "${SA_NAME}" \
    --display-name="TheMeteo Aero Batch Runner" \
    --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet
fi

# Grant write access ONLY on the target bucket
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectAdmin" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet

# Grant read-only access to the Cloudflare Gateway Worker HMAC service account
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${GATEWAY_READER_SA}" \
  --role="roles/storage.objectViewer" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet

# Grant permission for Cloud Scheduler to trigger Cloud Run Job
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/run.invoker" \
  --quiet

# 5. Deploy Cloud Run Job (2 vCPU / 8 Gi / 30 min / 1 retry — /tmp is tmpfs in Cloud Run)
CLOUDSDK_CORE_INTERACTIVE_UX_STYLE=OFF gcloud run jobs deploy "${JOB_NAME}" \
  --image="${IMAGE}" \
  --region="${REGION}" \
  --service-account="${SA_EMAIL}" \
  --cpu="2" \
  --memory="8Gi" \
  --task-timeout="30m" \
  --max-retries="1" \
  --tasks="1" \
  --set-env-vars="GCS_BUCKET=${BUCKET_NAME},GCS_PREFIX=${GCS_PREFIX},AERO_HOURS=48,AERO_WORKERS=7" \
  --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet

# 6. Schedule 4x/day UTC (runs 00Z/06Z/12Z/18Z available ~2h30 later -> 02:30, 08:30, 14:30, 20:30 UTC)
SCHED_URI="https://run.googleapis.com/v2/projects/${PROJECT_ID}/locations/${REGION}/jobs/${JOB_NAME}:run"
if gcloud scheduler jobs describe "${SCHEDULER_NAME}" \
  --location="${REGION}" --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet >/dev/null 2>&1; then
  gcloud scheduler jobs update http "${SCHEDULER_NAME}" \
    --location="${REGION}" \
    --schedule="30 2,8,14,20 * * *" \
    --time-zone="Etc/UTC" \
    --uri="${SCHED_URI}" \
    --http-method="POST" \
    --oauth-service-account-email="${SA_EMAIL}" \
    --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet
else
  gcloud scheduler jobs create http "${SCHEDULER_NAME}" \
    --location="${REGION}" \
    --schedule="30 2,8,14,20 * * *" \
    --time-zone="Etc/UTC" \
    --uri="${SCHED_URI}" \
    --http-method="POST" \
    --oauth-service-account-email="${SA_EMAIL}" \
    --project="${PROJECT_ID}" "${BILLING_ARGS[@]}" --quiet
fi

echo ""
echo "=== Terminé ! ==="
echo "Pour lancer un premier run immédiatement :"
echo "  gcloud run jobs execute ${JOB_NAME} --region=${REGION} --project=${PROJECT_ID} --wait --quiet"
