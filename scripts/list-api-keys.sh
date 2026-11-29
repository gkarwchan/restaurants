#!/usr/bin/env bash
set -euo pipefail

if ! command -v gcloud >/dev/null 2>&1; then
  echo "gcloud CLI is required to list API keys." >&2
  exit 1
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "python3 is required to format the API key list." >&2
  exit 1
fi

if [[ -z "${RESTAURANT_PROJECT_ID:-}" ]]; then
  echo "RESTAURANT_PROJECT_ID is not set; export it or load it from ~/.zshrc first." >&2
  exit 1
fi

gcloud services api-keys list \
  --project="$RESTAURANT_PROJECT_ID" \
  --format=json |
python3 -c '
import json
import sys

keys = json.load(sys.stdin)
print("NAME\tRESOURCE_ID")
for key in keys:
    resource_name = key.get("name", "")
    print("{}\t{}".format(
        key.get("displayName") or "(unnamed)",
        resource_name.rsplit("/", 1)[-1],
    ))
'
