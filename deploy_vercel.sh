#!/usr/bin/env bash
set -euo pipefail

echo "============================================================"
echo "  Dellivery NDR Rescue — Zero-Cost Vercel Deploy (No Card)"
echo "============================================================"
echo ""
echo "Enter your runtime credentials (input is hidden, never saved to repo):"
read -rsp "  Supabase DATABASE_URL (Session Pooler): " DATABASE_URL; echo ""
read -rsp "  GEMINI_API_KEY: " GEMINI_API_KEY; echo ""
read -rsp "  TMS_DEFAULT_API_KEY: " TMS_DEFAULT_API_KEY; echo ""

if [[ -z "$DATABASE_URL" || -z "$GEMINI_API_KEY" || -z "$TMS_DEFAULT_API_KEY" ]]; then
  echo "ERROR: DATABASE_URL, GEMINI_API_KEY, and TMS_DEFAULT_API_KEY are all required." >&2
  exit 1
fi

echo ""
echo "[1/4] Signing in to Vercel (free Hobby plan, no credit card required)..."
npx --yes vercel whoami >/dev/null 2>&1 || npx --yes vercel login

echo ""
echo "[2/4] Linking / creating Vercel project..."
npx --yes vercel link --yes

echo ""
echo "[3/4] Setting production environment variables in Vercel..."
set_env() {
  local key="$1"
  local val="$2"
  npx --yes vercel env rm "$key" production --yes >/dev/null 2>&1 || true
  printf '%s' "$val" | npx --yes vercel env add "$key" production >/dev/null
  echo "  Set $key"
}

set_env "EVAL_MODE" "true"
set_env "DISABLE_BACKGROUND_WORKER" "true"
set_env "TMS_BASE_URL" "https://d2fx6o52qv8n2b.cloudfront.net"
set_env "DATABASE_URL" "$DATABASE_URL"
set_env "GEMINI_API_KEY" "$GEMINI_API_KEY"
set_env "TMS_DEFAULT_API_KEY" "$TMS_DEFAULT_API_KEY"

echo ""
echo "[4/4] Deploying FastAPI + Frontend to Vercel Production..."
DEPLOY_URL="$(npx --yes vercel deploy --prod --yes | tail -n 1 | tr -d '[:space:]')"

echo ""
echo "Verifying live /health endpoint at $DEPLOY_URL/health ..."
HEALTH_OUT="$(curl -fsS "$DEPLOY_URL/health")"
echo "  Health check response: $HEALTH_OUT"

echo ""
echo "============================================================"
echo "  DEPLOYED SUCCESSFULLY (FREE HOBBY PLAN, $0)!"
echo "  Submission URL (UI + Eval Hooks): $DEPLOY_URL"
echo "============================================================"
