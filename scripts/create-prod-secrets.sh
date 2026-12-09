#!/usr/bin/env bash
set -euo pipefail
set +x
umask 077

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required to create Secret Manager secrets." >&2
  exit 1
fi

if [[ -z "${RESTAURANT_PROJECT_ID:-}" ]]; then
  echo "RESTAURANT_PROJECT_ID is not set; export it or load it from ~/.zshrc first." >&2
  exit 1
fi

if [[ $# -ne 0 ]]; then
  echo "Usage: $0" >&2
  exit 1
fi

PROJECT="$RESTAURANT_PROJECT_ID"

gcloud services enable secretmanager.googleapis.com \
  --project="$PROJECT" --quiet

ensure_secret_value() {
  local secret_name="$1"
  local prompt="$2"
  local enabled_version
  local secret_value

  if ! gcloud secrets describe "$secret_name" \
    --project="$PROJECT" >/dev/null 2>&1; then
    gcloud secrets create "$secret_name" \
      --replication-policy=automatic \
      --project="$PROJECT"
  fi

  enabled_version="$(gcloud secrets versions list "$secret_name" \
    --filter="state=ENABLED" \
    --limit=1 \
    --format='value(name)' \
    --project="$PROJECT")"
  if [[ -n "$enabled_version" ]]; then
    echo "$secret_name already has an enabled version in $PROJECT; leaving it unchanged."
    return
  fi

  if ! IFS= read -r -s -p "$prompt (input hidden): " secret_value; then
    printf '\n' >&2
    echo "Could not read the value for $secret_name." >&2
    exit 1
  fi
  printf '\n'
  if [[ -z "$secret_value" ]]; then
    echo "The value for $secret_name cannot be empty." >&2
    exit 1
  fi
  printf '%s' "$secret_value" |
    gcloud secrets versions add "$secret_name" \
      --data-file=- --project="$PROJECT"
  unset secret_value
  echo "Added a version for $secret_name in $PROJECT."
}

ensure_secret_value \
  BROWSER_MAP_KEY_PROD "Browser Google Maps API key"
ensure_secret_value \
  NEW_RELIC_OTLP_HEADERS "New Relic OTLP headers"
ensure_secret_value \
  SERVER_PLACES_KEY_PROD "Server-side Google Places API key"
ensure_secret_value \
  GEMINI_API_KEY_PROD "Gemini API key"

echo "Secret checks completed for $PROJECT."
