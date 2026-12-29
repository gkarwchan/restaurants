# Copilot Instructions

## Repository overview

This repository downloads Alberta Health Services inspection data and displays it in a web map.

- `ahs_scraper.py` is the standalone downloader. It uses only the Python standard library and writes `facilities`, `inspections`, and `violations` tables to SQLite.
- `geocode.py` enriches facilities with coordinates in `geocodes` and maintains geocoding run/request history in the SQLite database.
- `geocode_local.py` imports locally sourced address coordinates into `geocodes` without calling Google.
- `geocode_places.py` resolves missing coordinates from saved Google Place IDs and writes them to `geocodes` with source `google_places`.
- `place_matcher.py` looks up Google Place IDs and stores results separately in `google_places`, keyed by facility ID.
- `cloud_run.py` adapts the downloader for a Google Cloud Run Job: restore/upload SQLite snapshots to Cloud Storage, run the scraper, optionally geocode, and upload a final snapshot.
- `web/app.py` is a read-only FastAPI app that serves compact facility data and facility detail records from SQLite.
- `web/chat_agent.py` implements the Gemini restaurant/inspection chat tools using Function Calling and a read-only SQLite query path.
- `web/static/` contains the browser-only Google Maps UI. Facility filtering and marker rendering are in `app.js`.

The SQLite database is the integration boundary. The downloader, geocoder, web app, and Cloud Run entrypoint may all operate on the same `ahs.db`; normal `open_db()`/geocoder usage enables WAL mode, while the web app opens it read-only.

## Database structure and data flow

`ahs.db` is a SQLite database. Keep these tables and relationships as the contract between scripts:

- `facilities` — one AHS facility per row. `id` is the text primary key. The scraper stores normalized fields such as `name`, `facility_group`, `community`, `address_line1`, `city`, `province`, `postal_code`, `country`, combined `address`, `last_inspection_date`, `status`, `detail_url`, and raw source JSON. `listed_at` and `inspections_fetched_at` track scraper progress.
- `inspections` — one inspection per row. `id` is the text primary key; `facility_id` references `facilities.id`. Stores the inspection number, normalized ISO date, displayed date, type, action taken, raw JSON, and `violations_fetched_at`.
- `violations` — one violation per row. `inspection_id` references `inspections.id`; stores category/question, critical flag, status, comments, inspector comment, and raw JSON.
- `meta` — scraper key/value state, including the next facility-grid page.
- `geocodes` — one coordinate result per exact `facilities.address`, keyed by `address`. Includes latitude/longitude, Google Place ID (when available), formatted address, result status, timestamp, and source (`google` or a local importer).
- `geocode_runs` and `geocode_request_attempts` — run summaries and the local rolling request ledger used by `geocode.py`.
- `google_places` — one Places match record per AHS facility. `facilityId` is the primary key and references `facilities.id`; `place_id`, `match_status`, and `candidate_ids` are stored here, not on `facilities`. Multiple candidates are serialized as a JSON array. `place_matcher.py` creates this table and, when migrating an older database, transfers any legacy match values from `facilities` before dropping those old columns.
- `places_geocode_runs` and `places_geocode_request_attempts` — local run and rolling-request history used by `geocode_places.py`.

Population/enrichment flow:

1. `ahs_scraper.py` downloads facilities, then inspections keyed by facility ID, then violations keyed by inspection ID. Completion markers and conflict handling make normal reruns resumable; `--refresh` explicitly re-fetches completed inspection/violation data.
2. `geocode_local.py` imports local municipal/ODA coordinates; `geocode.py` geocodes remaining or stale addresses using the Google Geocoding API. Both use `geocodes`.
3. `place_matcher.py` separately searches Google Places (New), requesting only `places.id`, for pending facilities and writes results to `google_places`. It is not currently invoked by `cloud_run.py`.
4. `geocode_places.py` may then resolve addresses that have no successful geocode but have one unambiguous saved Place ID. It records separate Places request history and never overwrites a successful geocode.
5. `cloud_run.py` restores/uploads consistent SQLite snapshots, runs `ahs_scraper.py`, and optionally runs `geocode.py` when `GOOGLE_GEOCODING_API_KEY` is configured. The web app reads the database and does not populate it.

`place_matcher.py` defaults to `ahs.db`; `DATABASE_URL` may override it with a SQLite path or SQLite URL. It uses `GOOGLE_GEOCODING_API_KEY` for the Places API request, so that key must also have Places API (New) enabled. Its per-record commits and non-NULL status rows make runs resumable.

`geocode_places.py` uses `GOOGLE_GEOCODING_API_KEY`, defaults to `ahs.db`, and maintains a separate database-local 31-day, 9,900-attempt ledger. It retries failed HTTP requests and reserves every attempt. Ambiguous addresses with conflicting saved Place IDs are skipped.

## Map app details

- `web/app.py` serves `/` and a runtime-generated `/config.js`; the latter exposes the browser Maps key and Map ID, not the geocoding key.
- The browser fetches `/api/facilities` once, builds map markers from the compact response, and fetches `/api/facilities/{facility_id}` when a marker is selected. Keep this contract aligned with `web/static/app.js`.
- `/api/facilities` includes `hasPlaceInfo`, derived from a non-NULL `google_places.place_id`; the matching compact field and marker behavior must stay in sync. Markers preserve their inspection-status color and use a small information badge plus legend entry when Places details are available.
- The AHS detail panel shows “More info” only when its facility has a saved Place ID. This opens a browser dialog populated from `/api/facilities/{facility_id}/place`; its photo is proxied through `/api/facilities/{facility_id}/place/photo` so the Google Places key stays server-side. The popup displays available place details and photo author attribution.
- These Places endpoints use `GOOGLE_GEOCODING_API_KEY` server-side and require Places API (New) enabled. Do not expose this key in `/config.js` or browser code. Missing `google_places` tables or unmatched facilities should continue to omit the link and badge rather than break the map.
- The map uses the Maps JavaScript API's `maps` and `marker` libraries, advanced markers, and the marker-clusterer script loaded from `unpkg.com` in `web/static/index.html`.
- A map can run without coordinates or a browser key, but it will have no mapped facilities or show the key setup notice. Geocoding and map display use distinct Google API keys and credentials.

## Chat assistant

- The map includes a browser chat panel backed by `POST /api/chat`.
- `web/chat_agent.py` uses the `google-genai` SDK and Gemini Function Calling. The configured model is `gemini-3.5-flash-lite`.
- Restaurant discovery calls `search_google_places`, followed by `get_health_inspections` only for Place IDs returned by that search.
- Health-record questions use `query_inspection_database`, a bounded read-only SQLite tool.
- Generated SQL is limited to one `SELECT`/`WITH` statement, approved normalized tables and columns, parameter strings, 4,000 characters, 50 parameters, 100 rows, 1,000 characters per cell, and a 3-second progress-handler timeout.
- The chat tool rejects writes, DDL, PRAGMA, unapproved tables/columns/functions, raw JSON columns, and unbound SQL. It opens the database read-only and uses a SQLite authorizer.
- The browser retains at most 18 messages or a roughly 7,600-character history, removes a failed user turn, and posts the bounded conversation to `/api/chat`.
- Missing Gemini or Places configuration should be reported as a service error, not silently simulated.

## Setup and commands

The downloader needs Python 3.9+ and has no Python dependencies:

```sh
python3 ahs_scraper.py --limit 50
python3 ahs_scraper.py --phase facilities
python3 ahs_scraper.py --phase inspections --limit 50
python3 ahs_scraper.py --phase violations --limit 50
```

Use `--limit N` for a small end-to-end check. `--limit` applies per selected phase. `--refresh` re-fetches data already marked complete.

Full download and CSV export:

```sh
python3 ahs_scraper.py 2>&1 | tee run.log
python3 ahs_scraper.py --export-csv out/
```

The web app dependencies are separate:

```sh
python3 -m venv .venv
.venv/bin/pip install -r web/requirements.txt
```

The web dependency set includes FastAPI, Uvicorn, structlog, OpenTelemetry OTLP log
exporters, and `google-genai`.

Run it with the repository-local convenience script:

```sh
GOOGLE_MAPS_BROWSER_KEY=... ./run-web.sh
```

Or run directly:

```sh
cd web
GOOGLE_MAPS_BROWSER_KEY=... ../.venv/bin/uvicorn app:app --reload --host 127.0.0.1 --port 8000
```

The web app defaults to `../ahs.db` from `web/`; `AHS_DB` can override the path. `run-web.sh` resolves relative `AHS_DB` values from the repository root and validates that the file is a real SQLite database.

Chat setup:

```sh
export GEMINI_API_KEY=...
export GOOGLE_GEOCODING_API_KEY=...
# or set GOOGLE_MAPS_API_KEY for Places endpoints/chat
./run-web.sh
```

`GEMINI_API_KEY` enables the chat assistant. The server uses `GOOGLE_MAPS_API_KEY` first,
then `GOOGLE_GEOCODING_API_KEY`, for Places detail/photo lookups and chat Places search.

The app uses structured JSON logs and optional OpenTelemetry OTLP/HTTP log export. Set
`OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`, `OTEL_SERVICE_NAME`, and optionally
`OTEL_EXPORTER_OTLP_HEADERS` or `OTEL_EXPORTER_OTLP_ENDPOINT`. `run-web.sh` defaults to
a local Seq endpoint and adds `X-Seq-ApiKey=<SEQ_API_KEY>` when `SEQ_API_KEY` is set.
Browser Places events go through `/api/client-logs`; credentials remain server-side.

Geocoding requires `GOOGLE_GEOCODING_API_KEY`:

```sh
python3 geocode.py --dry-run
python3 geocode.py --postal-prefix T2G --dry-run
python3 geocode.py --postal-prefix T2G --yes
python3 geocode.py --history
```

Resolve addresses from saved Place IDs:

```sh
python3 geocode_places.py --dry-run
python3 geocode_places.py --limit 50
python3 geocode_places.py --history
python3 geocode_places.py --yes
```

This is the least expensive/most cache-aligned geocoding path when `google_places.place_id`
data already exists. It does not guarantee project-wide billing limits because its ledger
cannot see requests made by other scripts, machines, or clients.

The geocoder intentionally tracks and limits locally observed requests. Its default 31-day ledger cap is 9,900 attempts and cache entries are refreshed after 30 days.

Cloud Run:

```sh
docker build -t ahs-scraper .
pip install -r requirements.txt
GCS_BUCKET=... DB_PATH=/tmp/ahs.db python3 cloud_run.py --limit 50
```

Cloud deployment commands and required GCS service-account setup are documented in `README.md`. For the web image, build from `web/` only after copying a usable `ahs.db` into that directory:

```sh
cp ahs.db web/ahs.db
docker build -t ahs-web web/
```

The standard-library tests live under `tests/`; run them with `python3 -m unittest discover -s tests`. There is no `pytest` dependency, lint configuration, or package script. For downloader changes, use `python3 ahs_scraper.py --limit N` or the narrowest `--phase`; for geocoder selection changes, use `python3 geocode.py --dry-run` (never use a live run as a harmless test). For web changes, start the app with `./run-web.sh` and check `http://127.0.0.1:8000/`, `/config.js`, `/api/facilities`, and a facility detail route in a browser or with `curl`. API routes read the actual SQLite schema and data, so use a representative local database.

For chat or read-only SQL changes, run `python3 -m unittest tests/test_chat_agent.py`
and verify the `/api/chat` route with representative messages. For Places-to-geocode
changes, run `python3 -m unittest tests/test_geocode_places.py` and use
`python3 geocode_places.py --dry-run --limit N`; do not use a live run as a test.

For interactive browser checks, the repository `.mcp.json` configures the Playwright MCP server for Copilot CLI. It uses `npx` and requires Node.js 20+; after changing MCP config, reload the Copilot CLI session. The CLI loads `.mcp.json` only from a trusted workspace.

## Architecture and data flow

1. `ahs_scraper.py` obtains a Power Pages grid session and downloads facilities from the AHS entity-grid endpoint.
2. Inspection fetches are keyed by `facilities.id`; violation fetches are keyed by `inspections.id`.
3. Raw endpoint payloads are retained in `raw_json` columns while normalized fields are stored in dedicated columns.
4. `geocode.py` caches one coordinate record per distinct `facilities.address` in `geocodes`.
5. `/api/facilities` joins facilities to successful geocodes and performs latest-inspection and violation aggregates in SQL. Its JSON shape is a compact `fields`/`rows` pair consumed by `web/static/app.js`, including a `hasPlaceInfo` flag from `google_places`.
6. `/api/facilities/{facility_id}` supplies the detail panel, saved Place ID availability, and all retained inspections and violations for one facility. The Places detail and photo endpoints use that saved Place ID to proxy Google Places API (New) data without exposing the server key to the browser.

Use existing SQLite tables and SQL shape as the contract between these components. Do not add a separate ORM or service layer unless the task explicitly requires it.

## Key conventions

- Database work is resumable. Facility pagination uses `meta.facilities_next_page`; inspection and violation completion is tracked by `inspections_fetched_at` and `violations_fetched_at`. Preserve these markers and `ON CONFLICT` behavior when changing fetch logic.
- `--refresh` is the explicit opt-in for re-fetching records whose completion timestamps are already set. Normal reruns process only incomplete records.
- Downloader and geocoder network operations are thread-pooled and use shared, lock-protected throttling. SQLite writes in worker paths use a write lock plus `with db:` transactions.
- `Ctrl+C` and Cloud Run `SIGTERM` must leave committed rows usable and queued work discarded. Cloud snapshot consistency uses SQLite's backup API, not a raw file copy.
- HTML from the AHS API is cleaned by `clean()`/`loads_lenient()` conventions; dates should remain ISO `yyyy-mm-dd` in normalized columns.
- Facility type values are `Food`, `Personal Services`, `Aquatics`, and `Social Care`. Marker status is derived in `statusOf()` in `web/static/app.js`.
- Browser-rendered AHS text is escaped with `esc()` before HTML interpolation. Preserve that when extending detail markup.
- `/api/facilities` deliberately sends column-oriented compact rows for scale. If its result shape or `FACILITY_FIELDS` changes, update the `app.js` row-to-object mapping in the same change.
- Geocodes are keyed by the exact `facilities.address` value, so address normalization changes must be consistent across lookup and persistence. The `--dry-run` and `--history` modes report locally tracked usage; a `--yes` live run may incur Google API charges, and the local quota ledger cannot see usage from other projects or clients.
- Cloud Run restores the configured GCS object before scraping and uploads SQLite backup snapshots periodically and at completion. `GOOGLE_GEOCODING_API_KEY` enables geocoding after scraping; without it, the job only updates inspection data.
- The API key values are supplied at runtime: `GOOGLE_MAPS_BROWSER_KEY` is sent to the browser through `/config.js`, whereas `GOOGLE_GEOCODING_API_KEY` is used server-side by `geocode.py` and `place_matcher.py`. The key used by `place_matcher.py` must have Places API (New) enabled. Never put real keys in source, instruction files, or browser code.
- Environment variables: `GOOGLE_MAPS_BROWSER_KEY`, `GOOGLE_MAPS_MAP_ID`, `AHS_DB`, `DATABASE_URL` (SQLite override for `place_matcher.py`), `GOOGLE_GEOCODING_API_KEY`, `GOOGLE_MAPS_API_KEY` (optional server-side Places fallback), `GEMINI_API_KEY`, `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_SERVICE_NAME`, `SEQ_API_KEY`, `GCS_BUCKET`, `GCS_OBJECT`, `DB_PATH`, and `UPLOAD_EVERY_MIN`. Keep real API keys and credentials out of tracked files.
- `ahs.db` is Git LFS-managed. A missing or pointer-only database should be restored with `git lfs pull`; when copying a live database, include `ahs.db-wal` if it exists and stop the writer first.
- Do not run multiple downloader processes against the same database or Cloud Storage object. Keep Cloud Run jobs at one task because SQLite is single-file and shared state cannot be partitioned safely.

## Git LFS database file

`.gitattributes` contains `ahs.db filter=lfs diff=lfs merge=lfs -text`, so Git stores a small LFS pointer in the repository while the database binary is stored as a Git LFS object. Commit `3c7d64b` (`track db file`) added this rule and the database to LFS. `git lfs ls-files` lists the tracked database; `git lfs pull` downloads its object when a checkout has only the pointer.

The original setup used Git LFS tracking, then staged both the attributes rule and database so Git's LFS filter uploaded the binary object:

```sh
git lfs install
git lfs track ahs.db
git add .gitattributes ahs.db
git commit -m "Track database with Git LFS"
git push
```

The SQLite `-wal` and `-shm` sidecars are ignored and are not the versioned database snapshot. Stop writers before copying or committing a database; use SQLite's backup API for a consistent snapshot rather than copying the main file while it is being written. Stage the changed `ahs.db` normally with Git after the LFS rule is in place; the LFS filter handles the binary object.
