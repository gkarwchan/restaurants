#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SERVICE="${SERVICE:-ahs-map}"
REGION="${REGION:-northamerica-northeast2}"
PROJECT="${RESTAURANT_PROJECT_ID:-}"

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required to deploy the web app." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to prepare a consistent database snapshot." >&2
  exit 1
fi

if [[ -z "$PROJECT" ]]; then
  echo "Set RESTAURANT_PROJECT_ID in the environment or ~/.zshrc." >&2
  exit 1
fi

if [[ -n "${AHS_DB:-}" ]]; then
  case "$AHS_DB" in
    /*) DB_PATH="$AHS_DB" ;;
    *) DB_PATH="$PWD/$AHS_DB" ;;
  esac
else
  DB_PATH="$ROOT_DIR/ahs.db"
fi

if [[ ! -f "$DB_PATH" ]]; then
  echo "Database not found: $DB_PATH" >&2
  exit 1
fi

if ! python3 -c 'import sys; f = open(sys.argv[1], "rb"); sys.exit(f.read(16) != b"SQLite format 3\0")' "$DB_PATH"; then
  echo "Not a SQLite database: $DB_PATH" >&2
  echo "If this is a Git LFS pointer, install Git LFS and run 'git lfs pull'." >&2
  exit 1
fi

WEB_DB="$ROOT_DIR/web/ahs.db"
if [[ -e "$WEB_DB" && "$DB_PATH" -ef "$WEB_DB" ]]; then
  echo "AHS_DB must not point to the web image snapshot at $WEB_DB." >&2
  exit 1
fi

python3 - "$DB_PATH" "$WEB_DB" <<'PY'
import sqlite3
import sys

with sqlite3.connect(sys.argv[1]) as source, sqlite3.connect(sys.argv[2]) as target:
    source.execute("PRAGMA query_only = ON")
    source.backup(target)
PY

gcloud config set project "$PROJECT" --quiet
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com iam.googleapis.com \
  --project "$PROJECT"

RUNTIME_SERVICE_ACCOUNT_NAME="ahs-map-runtime"
RUNTIME_SERVICE_ACCOUNT="${RUNTIME_SERVICE_ACCOUNT_NAME}@${PROJECT}.iam.gserviceaccount.com"
if ! gcloud iam service-accounts describe "$RUNTIME_SERVICE_ACCOUNT" \
  --project "$PROJECT" >/dev/null 2>&1; then
  gcloud iam service-accounts create "$RUNTIME_SERVICE_ACCOUNT_NAME" \
    --display-name="AHS map Cloud Run runtime" \
    --project "$PROJECT"
fi

grant_secret_access() {
  local secret_name="$1"
  local output

  for attempt in 1 2 3 4 5; do
    if output="$(gcloud secrets add-iam-policy-binding "$secret_name" \
      --member="serviceAccount:${RUNTIME_SERVICE_ACCOUNT}" \
      --role="roles/secretmanager.secretAccessor" \
      --project "$PROJECT" --quiet 2>&1)"; then
      printf '%s\n' "$output"
      return 0
    fi

    if [[ "$output" != *"Service account ${RUNTIME_SERVICE_ACCOUNT} does not exist."* ]] ||
      (( attempt == 5 )); then
      printf '%s\n' "$output" >&2
      return 1
    fi

    echo "Waiting for the new service account to propagate before retrying secret access binding..." >&2
    sleep "$((attempt * 2))"
  done
}

grant_secret_access SERVER_PLACES_KEY_PROD
grant_secret_access BROWSER_MAP_KEY_PROD

DEPLOY_ARGS=()
if [[ -n "${GOOGLE_MAPS_MAP_ID:-}" ]]; then
  DEPLOY_ARGS+=(--update-env-vars "GOOGLE_MAPS_MAP_ID=${GOOGLE_MAPS_MAP_ID}")
fi

gcloud run deploy "$SERVICE" \
  --source "$ROOT_DIR/web" \
  --region "$REGION" \
  --project "$PROJECT" \
  --allow-unauthenticated \
  --service-account "$RUNTIME_SERVICE_ACCOUNT" \
  --remove-env-vars "GOOGLE_GEOCODING_API_KEY,GOOGLE_MAPS_BROWSER_KEY" \
  --update-secrets "GOOGLE_GEOCODING_API_KEY=SERVER_PLACES_KEY_PROD:latest,GOOGLE_MAPS_BROWSER_KEY=BROWSER_MAP_KEY_PROD:latest" \
  "${DEPLOY_ARGS[@]}"
