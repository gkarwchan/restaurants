#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

SERVICE="${SERVICE:-ahs-map}"
REGION="${REGION:-us-central1}"
OLD_REGION="${OLD_REGION:-northamerica-northeast2}"
PROJECT="${RESTAURANT_PROJECT_ID:-}"
DOMAIN="${DOMAIN:-}"
BASE_DOMAIN="${BASE_DOMAIN:-}"
VERIFY_ONLY=0

usage() {
  cat <<'EOF'
Deploy the AHS map to Cloud Run, optionally mapping a custom domain.

Usage:
  RESTAURANT_PROJECT_ID=PROJECT_ID \
  DOMAIN=map.example.com \
  BASE_DOMAIN=example.com \
  ./deploy-web.sh [--verify-only]

For deployment without a custom domain, omit DOMAIN and BASE_DOMAIN.

Required secrets in Secret Manager:
  SERVER_PLACES_KEY_PROD
  BROWSER_MAP_KEY_PROD
  NEW_RELIC_OTLP_HEADERS
  GEMINI_API_KEY_PROD

Optional environment:
  OTEL_EXPORTER_OTLP_LOGS_ENDPOINT  New Relic OTLP logs endpoint

Options:
  --verify-only  Skip build/deploy/mapping creation and only wait for the
                 existing domain mapping to become Ready.
  -h, --help     Show this help.

After adding the DNS records printed by the script, either wait for it to
finish or rerun with --verify-only. The old service is only deleted after the
new domain is Ready and you explicitly confirm the deletion.
EOF
}

for arg in "$@"; do
  case "$arg" in
    --verify-only) VERIFY_ONLY=1 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $arg" >&2; usage >&2; exit 2 ;;
  esac
done

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required to deploy the web app." >&2
  exit 1
fi

if [[ -z "$PROJECT" ]]; then
  echo "Set RESTAURANT_PROJECT_ID in the environment." >&2
  exit 1
fi

if (( VERIFY_ONLY == 0 )); then
  if [[ -n "$DOMAIN" ]]; then
    if [[ -z "$BASE_DOMAIN" ]]; then
      BASE_DOMAIN="${DOMAIN#*.}"
      echo "Using BASE_DOMAIN=$BASE_DOMAIN. Set BASE_DOMAIN explicitly for domains with multi-part suffixes." >&2
    fi

    echo "Check domain ownership verified for your Google account:"
    gcloud domains list-user-verified
    read -r -p "Is $BASE_DOMAIN verified for your Google account? [y/N] " verified
    if [[ ! "$verified" =~ ^[Yy]$ ]]; then
      echo "Verify it with: gcloud domains verify $BASE_DOMAIN"
      echo "Complete Google's ownership check, then rerun this script."
      exit 0
    fi
  fi

  if ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required to prepare a consistent database snapshot." >&2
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
  grant_secret_access NEW_RELIC_OTLP_HEADERS
  grant_secret_access GEMINI_API_KEY_PROD

  DEPLOY_ARGS=()
  DEPLOY_ENV_VARS=()
  if [[ -n "${GOOGLE_MAPS_MAP_ID:-}" ]]; then
    DEPLOY_ENV_VARS+=("GOOGLE_MAPS_MAP_ID=${GOOGLE_MAPS_MAP_ID}")
  fi
  if [[ -n "${OTEL_EXPORTER_OTLP_LOGS_ENDPOINT:-}" ]]; then
    DEPLOY_ENV_VARS+=("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT=${OTEL_EXPORTER_OTLP_LOGS_ENDPOINT}")
  fi
  if (( ${#DEPLOY_ENV_VARS[@]} )); then
    DEPLOY_ARGS+=(--update-env-vars "$(IFS=,; echo "${DEPLOY_ENV_VARS[*]}")")
  fi

  gcloud run deploy "$SERVICE" \
    --source "$ROOT_DIR/web" \
    --region "$REGION" \
    --project "$PROJECT" \
    --allow-unauthenticated \
    --service-account "$RUNTIME_SERVICE_ACCOUNT" \
    --min 0 \
    --max 2 \
    --cpu 1 \
    --memory 512Mi \
    --concurrency 8 \
    --remove-env-vars "GOOGLE_GEOCODING_API_KEY,GOOGLE_MAPS_BROWSER_KEY,GEMINI_API_KEY,OTEL_EXPORTER_OTLP_HEADERS" \
    --update-secrets "GOOGLE_GEOCODING_API_KEY=SERVER_PLACES_KEY_PROD:latest,GOOGLE_MAPS_BROWSER_KEY=BROWSER_MAP_KEY_PROD:latest,OTEL_EXPORTER_OTLP_HEADERS=NEW_RELIC_OTLP_HEADERS:latest,GEMINI_API_KEY=GEMINI_API_KEY_PROD:latest" \
    "${DEPLOY_ARGS[@]}"

  if [[ -n "$DOMAIN" ]]; then
    if ! gcloud beta run domain-mappings describe \
      --domain "$DOMAIN" --region "$REGION" --project "$PROJECT" >/dev/null 2>&1; then
      gcloud beta run domain-mappings create \
        --service "$SERVICE" \
        --domain "$DOMAIN" \
        --region "$REGION" \
        --project "$PROJECT"
    fi

    echo
    echo "Add every record below at your DNS provider. Do not guess or omit records:"
    gcloud beta run domain-mappings describe \
      --domain "$DOMAIN" \
      --region "$REGION" \
      --project "$PROJECT" \
      --format="yaml(status.conditions,status.resourceRecords)"
    echo
    read -r -p "After saving those DNS records, press Enter to check SSL readiness (Ctrl-C to stop)."
  else
    echo
  fi
else
  if [[ -z "$DOMAIN" ]]; then
    echo "Set DOMAIN to the existing custom hostname for --verify-only." >&2
    exit 1
  fi
fi

mapping_ready() {
  local mapping_json
  mapping_json="$(gcloud beta run domain-mappings describe \
    --domain "$DOMAIN" \
    --region "$REGION" \
    --project "$PROJECT" \
    --format=json)"
  printf '%s' "$mapping_json" | python3 -c '
import json
import sys
mapping = json.load(sys.stdin)
conditions = mapping.get("status", {}).get("conditions", [])
ready = next((item for item in conditions if item.get("type") == "Ready"), {})
sys.exit(0 if ready.get("status") == "True" else 1)
'
}

if [[ -n "$DOMAIN" ]]; then
  if (( VERIFY_ONLY == 1 )) && ! command -v python3 >/dev/null 2>&1; then
    echo "python3 is required to check domain mapping status." >&2
    exit 1
  fi

  echo "Waiting for Cloud Run mapping and managed certificate to become Ready (can take up to 24 hours)..."
  while true; do
    if mapping_ready; then
      break
    fi
    gcloud beta run domain-mappings describe \
      --domain "$DOMAIN" \
      --region "$REGION" \
      --project "$PROJECT" \
      --format="yaml(status.conditions)"
    sleep 60
  done

  echo "Domain mapping is Ready: https://$DOMAIN"
  echo "Restrict the browser Maps key to https://$DOMAIN/* and the Maps JavaScript API."
else
  SERVICE_URL="$(gcloud run services describe "$SERVICE" \
    --region "$REGION" \
    --project "$PROJECT" \
    --format='value(status.url)')"
  echo "Cloud Run deployment is ready: $SERVICE_URL"
  echo "Restrict the browser Maps key to $SERVICE_URL/* and the Maps JavaScript API."
fi

echo "Set a monthly Cloud Billing budget alert; alerts notify but do not cap charges."

if gcloud run services describe "$SERVICE" --region "$OLD_REGION" \
  --project "$PROJECT" >/dev/null 2>&1; then
  echo
  echo "Old service still exists in $OLD_REGION. Deleting it is optional and destructive."
  read -r -p "Type DELETE to remove $SERVICE from $OLD_REGION: " confirm_delete
  if [[ "$confirm_delete" == "DELETE" ]]; then
    gcloud run services delete "$SERVICE" \
      --region "$OLD_REGION" \
      --project "$PROJECT" \
      --quiet
    echo "Old Cloud Run service deleted. Artifact Registry images were not deleted."
    echo "Review old images before removing any: gcloud artifacts repositories list --project $PROJECT"
  else
    echo "Old Cloud Run service left untouched."
  fi
fi
