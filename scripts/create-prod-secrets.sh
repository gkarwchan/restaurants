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

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 SERVER_PLACES_KEY_RESOURCE_ID BROWSER_MAP_KEY_RESOURCE_ID" >&2
  exit 1
fi

PROJECT="$RESTAURANT_PROJECT_ID"
SERVER_KEY_RESOURCE="$1"
BROWSER_KEY_RESOURCE="$2"

gcloud services enable secretmanager.googleapis.com \
  --project="$PROJECT" --quiet

if ! SERVER_PLACES_KEY="$(gcloud services api-keys get-key-string "$SERVER_KEY_RESOURCE" \
  --project="$PROJECT" --format='value(keyString)')"; then
  echo "Could not retrieve the production Places key string." >&2
  exit 1
fi

if [[ -z "$SERVER_PLACES_KEY" ]]; then
  echo "No key string returned for the production Places key resource." >&2
  exit 1
fi

if ! BROWSER_MAP_KEY="$(gcloud services api-keys get-key-string "$BROWSER_KEY_RESOURCE" \
  --project="$PROJECT" --format='value(keyString)')"; then
  echo "Could not retrieve the browser Maps key string." >&2
  exit 1
fi

if [[ -z "$BROWSER_MAP_KEY" ]]; then
  echo "No key string returned for the browser Maps key resource." >&2
  exit 1
fi

ensure_secret() {
  local secret_name="$1"
  if ! gcloud secrets describe "$secret_name" --project="$PROJECT" >/dev/null 2>&1; then
    gcloud secrets create "$secret_name" \
      --replication-policy=automatic \
      --project="$PROJECT"
  fi
}

ensure_secret SERVER_PLACES_KEY_PROD
printf '%s' "$SERVER_PLACES_KEY" |
  gcloud secrets versions add SERVER_PLACES_KEY_PROD \
    --data-file=- --project="$PROJECT"

ensure_secret BROWSER_MAP_KEY_PROD
printf '%s' "$BROWSER_MAP_KEY" |
  gcloud secrets versions add BROWSER_MAP_KEY_PROD \
    --data-file=- --project="$PROJECT"
unset SERVER_PLACES_KEY BROWSER_MAP_KEY

echo "Secret versions added in project $PROJECT."
