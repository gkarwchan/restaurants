
printf 'GOOGLE_MAPS_BROWSER_KEY=%q\n' "$GOOGLE_MAPS_BROWSER_KEY"
printf 'GOOGLE_GEOCODING_API_KEY=%q\n' "$GOOGLE_GEOCODING_API_KEY"
printf 'RESTAURANT_PROJECT_ID=%q\n' "$RESTAURANT_PROJECT_ID"
printf 'GEMINI_API_KEY=%q\n' "$GEMINI_API_KEY"
# printf 'GOOGLE_GEOCODING_API_KEY'

# curl -sS \
  # -H "Authorization: Bearer $(gcloud auth print-access-token)" \
  # "https://apikeys.googleapis.com/v2/projects/${RESTAURANT_PROJECT_ID}/locations/global/keys/e5950b3b-ebaf-42b0-8670-d770b2fb028a" \
  # | jq '.restrictions.apiTargets'
