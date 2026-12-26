#!/usr/bin/env bash
set -euo pipefail

: "${RESTAURANT_PROJECT_ID:?Set RESTAURANT_PROJECT_ID first}"

FREE_CAP="${FREE_CAP:-10000}"
SERVICES=("places.googleapis.com" "geocoding-backend.googleapis.com")

# 1st of the current calendar month at 00:00:00 UTC (matches month-to-date window)
START_TIME="$(date -u +%Y-%m-01T00:00:00Z)"
END_TIME="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

printf "Project: %s\nWindow:  %s -> %s (assumed cap: %s/service)\n\n" \
  "$RESTAURANT_PROJECT_ID" "$START_TIME" "$END_TIME" "$FREE_CAP"
printf "%-35s %12s %14s\n" "SERVICE" "REQUESTS" "EST_REMAINING"
printf "%-35s %12s %14s\n" "-------" "--------" "-------------"

for svc in "${SERVICES[@]}"; do
  # Query Cloud Monitoring time series for request_count; fall back to 0 if no series exist
  raw_json="$(gcloud monitoring time-series list \
    --project="$RESTAURANT_PROJECT_ID" \
    --filter="metric.type=\"serviceruntime.googleapis.com/api/request_count\" AND resource.labels.service=\"${svc}\"" \
    --interval-start-time="$START_TIME" \
    --interval-end-time="$END_TIME" \
    --format=json 2>/dev/null || echo "[]")"

  used="$(python3 -c '
import json, sys
data = json.load(sys.stdin)
total = 0
for series in data:
    for pt in series.get("points", []):
        v = pt.get("value", {})
        if "int64Value" in v:
            total += int(v["int64Value"])
        elif "doubleValue" in v:
            total += float(v["doubleValue"])
print(int(round(total)))
' <<< "$raw_json")"

  remaining=$(( FREE_CAP - used ))
  if (( remaining < 0 )); then
    remaining=0
  fi

  printf "%-35s %12d %14d\n" "$svc" "$used" "$remaining"
done