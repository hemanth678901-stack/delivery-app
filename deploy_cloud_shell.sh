#!/usr/bin/env bash
set -euo pipefail

SERVICE_NAME="dellivery-ndr-rescue"
REGION="us-central1"

echo "============================================================"
echo "  Dellivery NDR Rescue — One-Command Google Cloud Shell Deploy"
echo "============================================================"

# 1. Resolve Google Cloud Project ID
DEFAULT_PROJECT="$(gcloud config get-value project 2>/dev/null || true)"
if [[ -n "$DEFAULT_PROJECT" && "$DEFAULT_PROJECT" != "(unset)" ]]; then
  read -rp "Google Cloud / Firebase Project ID [$DEFAULT_PROJECT]: " PROJECT_ID
  PROJECT_ID="${PROJECT_ID:-$DEFAULT_PROJECT}"
else
  read -rp "Google Cloud / Firebase Project ID: " PROJECT_ID
fi

if [[ -z "$PROJECT_ID" ]]; then
  echo "ERROR: Project ID is required." >&2
  exit 1
fi

gcloud config set project "$PROJECT_ID" >/dev/null

# 2. Collect secrets securely (never written to repo files)
echo ""
echo "Enter your runtime credentials (input is hidden):"
read -rsp "  Supabase DATABASE_URL (Session Pooler): " DATABASE_URL; echo ""
read -rsp "  GEMINI_API_KEY: " GEMINI_API_KEY; echo ""
read -rsp "  TMS_DEFAULT_API_KEY: " TMS_DEFAULT_API_KEY; echo ""

if [[ -z "$DATABASE_URL" || -z "$GEMINI_API_KEY" || -z "$TMS_DEFAULT_API_KEY" ]]; then
  echo "ERROR: DATABASE_URL, GEMINI_API_KEY, and TMS_DEFAULT_API_KEY are all required." >&2
  exit 1
fi

# 3. Enable required Cloud Run & Cloud Build APIs
echo ""
echo "[1/3] Enabling Cloud Run, Cloud Build, and Artifact Registry APIs..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  --project "$PROJECT_ID"

# 4. Write temporary env-vars YAML (handles special characters in Supabase password safely)
ENV_FILE="$(mktemp)"
trap 'rm -f "$ENV_FILE"' EXIT

python3 - "$ENV_FILE" "$DATABASE_URL" "$GEMINI_API_KEY" "$TMS_DEFAULT_API_KEY" << 'PYEOF'
import json, sys
out, db_url, gemini_key, tms_key = sys.argv[1:5]
env = {
    "EVAL_MODE": "true",
    "DISABLE_BACKGROUND_WORKER": "false",
    "WORKER_INTERVAL_SECONDS": "30",
    "REMINDER_DELAY_MINUTES": "240",
    "TMS_BASE_URL": "https://d2fx6o52qv8n2b.cloudfront.net",
    "DATABASE_URL": db_url,
    "GEMINI_API_KEY": gemini_key,
    "TMS_DEFAULT_API_KEY": tms_key,
}
with open(out, "w", encoding="utf-8") as f:
    for k, v in env.items():
        f.write(f"{k}: {json.dumps(v)}\n")
PYEOF

# 5. Build & deploy FastAPI + Frontend + Async Worker to Cloud Run
echo ""
echo "[2/3] Deploying $SERVICE_NAME to Cloud Run ($REGION)..."
gcloud run deploy "$SERVICE_NAME" \
  --source . \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --platform managed \
  --allow-unauthenticated \
  --port 7860 \
  --memory 512Mi \
  --min-instances 0 \
  --max-instances 3 \
  --env-vars-file "$ENV_FILE"

SERVICE_URL="$(gcloud run services describe "$SERVICE_NAME" \
  --project "$PROJECT_ID" \
  --region "$REGION" \
  --format 'value(status.url)')"

# 6. Smoke-test /health
echo ""
echo "[3/3] Verifying live /health endpoint..."
HEALTH_OUT="$(curl -fsS "$SERVICE_URL/health")"
echo "  Health check response: $HEALTH_OUT"

echo ""
echo "============================================================"
echo "  DEPLOYED SUCCESSFULLY!"
echo "  Submission URL (UI + Eval Hooks): $SERVICE_URL"
echo "============================================================"

# 7. Optional: Also wire Firebase Hosting (https://<project>.web.app) to Cloud Run
echo ""
read -rp "Also connect Firebase Hosting (https://${PROJECT_ID}.web.app) to this backend? [y/N]: " LINK_FB
if [[ "${LINK_FB,,}" == "y" ]]; then
  if ! command -v firebase >/dev/null 2>&1; then
    echo "Installing firebase-tools globally in Cloud Shell..."
    npm install -g firebase-tools
  fi
  cat > .firebaserc << EOF
{
  "projects": {
    "default": "${PROJECT_ID}"
  }
}
EOF
  cp firebase.cloudrun.json firebase.json
  firebase deploy --only hosting --project "$PROJECT_ID"
  echo "  Firebase Hosting URL: https://${PROJECT_ID}.web.app"
fi
