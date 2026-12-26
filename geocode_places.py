#!/usr/bin/env python3
"""Fill missing facility geocodes from saved Google Place IDs."""
import argparse
import http.client
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from geocode import ensure_schema, now

PLACES_BASE_URL = "https://places.googleapis.com/v1/places"
FIELD_MASK = "formattedAddress,location"
REQUEST_WINDOW_LIMIT = 9900
REQUEST_WINDOW_DAYS = 31
MAX_RETRIES = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS places_geocode_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    completed_at TEXT,
    places_selected INTEGER NOT NULL DEFAULT 0,
    api_requests INTEGER NOT NULL DEFAULT 0,
    ok_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS places_geocode_request_attempts (
    id INTEGER PRIMARY KEY,
    run_id INTEGER REFERENCES places_geocode_runs(id),
    place_id TEXT NOT NULL,
    attempted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_places_geocode_attempts_time
    ON places_geocode_request_attempts(attempted_at);
"""


class PlacesRequestError(Exception):
    """A Google Places request failed permanently or exhausted its retries."""


class RequestWindowLimit(Exception):
    """The local rolling Places request limit has been reached."""


def ensure_places_schema(db):
    db.executescript(SCHEMA)
    db.commit()


def request_window_start():
    return (datetime.now(timezone.utc) - timedelta(days=REQUEST_WINDOW_DAYS)).isoformat(
        timespec="seconds"
    )


def requests_in_window(db):
    return db.execute(
        "SELECT COUNT(*) FROM places_geocode_request_attempts WHERE attempted_at >= ?",
        (request_window_start(),),
    ).fetchone()[0]


def seed_usage_baseline(db):
    cutoff = request_window_start()
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("""
            INSERT INTO places_geocode_request_attempts (place_id, attempted_at)
            SELECT g.place_id, g.geocoded_at
            FROM geocodes g
            WHERE g.geocoded_at >= ?
              AND g.source = 'google_places'
              AND g.place_id IS NOT NULL
              AND NOT EXISTS (
                  SELECT 1 FROM places_geocode_request_attempts a
                  WHERE a.place_id = g.place_id
                    AND a.attempted_at <= g.geocoded_at
              )
        """, (cutoff,))
        db.commit()
    except Exception:
        db.rollback()
        raise


def reserve_request(db, run_id, place_id):
    attempted_at = now()
    cutoff = request_window_start()
    db.execute("BEGIN IMMEDIATE")
    try:
        used = db.execute(
            "SELECT COUNT(*) FROM places_geocode_request_attempts WHERE attempted_at >= ?",
            (cutoff,),
        ).fetchone()[0]
        if used >= REQUEST_WINDOW_LIMIT:
            raise RequestWindowLimit
        db.execute(
            """INSERT INTO places_geocode_request_attempts
               (run_id, place_id, attempted_at) VALUES (?, ?, ?)""",
            (run_id, place_id, attempted_at),
        )
        db.execute(
            "UPDATE places_geocode_runs SET api_requests = api_requests + 1 WHERE id = ?",
            (run_id,),
        )
        db.commit()
    except Exception:
        db.rollback()
        raise


def pending_places(db):
    by_address = {}
    rows = db.execute("""
        SELECT DISTINCT f.address, gp.place_id
        FROM facilities f
        JOIN google_places gp ON gp.facilityId = f.id
        WHERE f.address IS NOT NULL AND trim(f.address) != ''
          AND gp.place_id IS NOT NULL AND trim(gp.place_id) != ''
          AND NOT EXISTS (
              SELECT 1 FROM geocodes g
              WHERE g.address = f.address AND g.status = 'OK'
                AND g.lat IS NOT NULL AND g.lng IS NOT NULL
          )
        ORDER BY f.address, gp.place_id
    """)
    for address, place_id in rows:
        by_address.setdefault(address, set()).add(place_id)

    ambiguous = {address for address, ids in by_address.items() if len(ids) > 1}
    places = {}
    for address, ids in by_address.items():
        if address not in ambiguous:
            places.setdefault(next(iter(ids)), []).append(address)
    return places, ambiguous


def save_geocode(db, place_id, addresses, formatted_address, lat, lng):
    with db:
        db.executemany("""
            INSERT INTO geocodes
                (address, lat, lng, place_id, location_type, formatted_address,
                 status, geocoded_at, source)
            VALUES (?, ?, ?, ?, NULL, ?, 'OK', ?, 'google_places')
            ON CONFLICT(address) DO UPDATE SET
                lat = excluded.lat,
                lng = excluded.lng,
                place_id = excluded.place_id,
                location_type = NULL,
                formatted_address = excluded.formatted_address,
                status = 'OK',
                geocoded_at = excluded.geocoded_at,
                source = 'google_places'
            WHERE COALESCE(geocodes.status, '') != 'OK'
               OR geocodes.lat IS NULL OR geocodes.lng IS NULL
        """, [
            (address, lat, lng, place_id, formatted_address, now())
            for address in addresses
        ])


def finish_run(db, run_id, status, ok_count, error_count):
    with db:
        db.execute("""
            UPDATE places_geocode_runs
            SET completed_at = ?, status = ?, ok_count = ?, error_count = ?
            WHERE id = ?
        """, (now(), status, ok_count, error_count, run_id))


def show_progress(db, run_id, processed, total, ok_count, error_count, started, final=False):
    elapsed = max(time.monotonic() - started, 0.001)
    rate = processed / elapsed
    eta = int(max(0, total - processed) / rate) if rate else 0
    requests = db.execute(
        "SELECT api_requests FROM places_geocode_runs WHERE id = ?", (run_id,)
    ).fetchone()[0]
    label = "Final" if final else "Progress"
    print(
        f"{label}: {processed}/{total} Place IDs processed; resolved={ok_count}, "
        f"errors={error_count}, API attempts={requests}, ETA={eta}s",
        file=sys.stderr,
        flush=True,
    )


def show_history(db):
    used = requests_in_window(db)
    print(f"Rolling {REQUEST_WINDOW_DAYS}-day window: {used}/{REQUEST_WINDOW_LIMIT} "
          f"locally tracked Places requests "
          f"({max(0, REQUEST_WINDOW_LIMIT - used)} remaining)")
    runs = db.execute("""
        SELECT id, started_at, completed_at, places_selected, api_requests,
               ok_count, error_count, status
        FROM places_geocode_runs ORDER BY id DESC LIMIT 20
    """).fetchall()
    if not runs:
        print("No Place ID geocoding runs recorded.")
        return
    print("Recent runs (UTC):")
    for row in runs:
        run_id, started, completed, selected, requests, ok, errors, status = row
        print(f"  #{run_id} {started}–{completed or 'running'}: "
              f"selected={selected}, requests={requests}, ok={ok}, "
              f"errors={errors}, status={status}")


class PlacesGeocoder:
    def __init__(self, api_key, rate_limit, reserve):
        self.api_key = api_key
        self.interval = 60.0 / rate_limit
        self.reserve = reserve
        self.next_request_at = 0.0

    def _pace(self):
        wait = self.next_request_at - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        self.next_request_at = time.monotonic() + self.interval

    def geocode(self, place_id):
        encoded_id = urllib.parse.quote(place_id, safe="")
        url = f"{PLACES_BASE_URL}/{encoded_id}"
        request = urllib.request.Request(
            url,
            headers={
                "X-Goog-Api-Key": self.api_key,
                "X-Goog-FieldMask": FIELD_MASK,
            },
        )

        for attempt in range(MAX_RETRIES + 1):
            self._pace()
            self.reserve(place_id)
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    data = json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as error:
                retryable = error.code == 429 or 500 <= error.code <= 599
                error.close()
                if not retryable or attempt == MAX_RETRIES:
                    raise PlacesRequestError(
                        f"Google Places HTTP {error.code}"
                    ) from None
                time.sleep(min(60, 2 ** attempt * 2))
                continue
            except (urllib.error.URLError, TimeoutError, OSError,
                    http.client.HTTPException) as error:
                if attempt == MAX_RETRIES:
                    raise PlacesRequestError(f"Google Places request failed: {error}") from None
                time.sleep(min(60, 2 ** attempt * 2))
                continue
            except (UnicodeDecodeError, json.JSONDecodeError) as error:
                raise PlacesRequestError(f"Invalid Google Places response: {error}") from None

            if not isinstance(data, dict):
                raise PlacesRequestError("Google Places returned an invalid response")
            formatted_address = data.get("formattedAddress")
            location = data.get("location")
            if not isinstance(formatted_address, str) or not formatted_address.strip():
                raise PlacesRequestError("Google Places response has no formatted address")
            if not isinstance(location, dict):
                raise PlacesRequestError("Google Places response has no location")
            try:
                lat = float(location["latitude"])
                lng = float(location["longitude"])
            except (KeyError, TypeError, ValueError) as error:
                raise PlacesRequestError("Google Places response has invalid coordinates") from error
            if not math.isfinite(lat) or not math.isfinite(lng) or not (
                -90 <= lat <= 90 and -180 <= lng <= 180
            ):
                raise PlacesRequestError("Google Places response has invalid coordinates")
            return formatted_address, lat, lng
        raise PlacesRequestError("Google Places request retries exhausted")


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="ahs.db", help="SQLite database (default: ahs.db)")
    parser.add_argument(
        "--key", default=os.environ.get("GOOGLE_GEOCODING_API_KEY"),
        help="API key (default: $GOOGLE_GEOCODING_API_KEY)",
    )
    parser.add_argument("--limit", type=int, default=0, help="process at most this many Place IDs")
    parser.add_argument(
        "--rate-limit", type=float, default=60,
        help="maximum request rate per minute (default: 60; max: 90)",
    )
    parser.add_argument("--dry-run", action="store_true", help="preview without API requests")
    parser.add_argument("--history", action="store_true", help="show recent runs and usage")
    parser.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if not 0 < args.rate_limit <= 90:
        parser.error("--rate-limit must be greater than 0 and no more than 90")
    return args


def main():
    args = parse_args()
    db = sqlite3.connect(args.db, timeout=30)
    db.execute("PRAGMA busy_timeout = 30000")
    try:
        ensure_schema(db)
        ensure_places_schema(db)
        seed_usage_baseline(db)
        if args.history:
            show_history(db)
            return

        places, ambiguous = pending_places(db)
        used = requests_in_window(db)
        remaining = max(0, REQUEST_WINDOW_LIMIT - used)
        selection_limit = min(remaining, args.limit) if args.limit else remaining
        todo = list(places.items())[:selection_limit]
        print(
            f"{sum(map(len, places.values())):,} addresses across {len(places):,} "
            f"unique Place IDs pending; {len(ambiguous):,} ambiguous addresses skipped; "
            f"selecting {len(todo):,} within rolling {REQUEST_WINDOW_DAYS}-day usage "
            f"{used}/{REQUEST_WINDOW_LIMIT}."
        )
        with db:
            run_id = db.execute("""
                INSERT INTO places_geocode_runs
                    (started_at, places_selected, status)
                VALUES (?, ?, 'running')
            """, (now(), len(todo))).lastrowid
        if args.dry_run:
            finish_run(db, run_id, "dry_run", 0, 0)
            return
        if not todo:
            status = "request_window_cap_reached" if places and not remaining else "no_work"
            finish_run(db, run_id, status, 0, 0)
            return
        if not args.key:
            finish_run(db, run_id, "missing_api_key", 0, 0)
            sys.exit("No API key: set GOOGLE_GEOCODING_API_KEY or pass --key")
        if not args.yes and input(
            f"Send Google Places requests for up to {len(todo)} Place IDs? "
            f"Retries count against the local {REQUEST_WINDOW_DAYS}-day limit. [y/N] "
        ).strip().lower() != "y":
            finish_run(db, run_id, "cancelled", 0, 0)
            return

        geocoder = PlacesGeocoder(
            args.key, args.rate_limit,
            lambda place_id: reserve_request(db, run_id, place_id),
        )
        ok_count = error_count = 0
        processed = 0
        started = time.monotonic()
        cap_reached = False
        interrupted = False
        try:
            for place_id, addresses in todo:
                try:
                    formatted_address, lat, lng = geocoder.geocode(place_id)
                    save_geocode(db, place_id, addresses, formatted_address, lat, lng)
                    ok_count += 1
                except RequestWindowLimit:
                    cap_reached = True
                    print(
                        f"Local {REQUEST_WINDOW_DAYS}-day Places request cap reached; stopping.",
                        file=sys.stderr,
                    )
                    break
                except PlacesRequestError as error:
                    error_count += 1
                    print(f"Place ID {place_id!r}: {error}", file=sys.stderr)
                processed += 1
                if processed % 25 == 0:
                    show_progress(
                        db, run_id, processed, len(todo), ok_count,
                        error_count, started,
                    )
        except KeyboardInterrupt:
            interrupted = True
            print("Interrupted; saved results are retained for the next run.", file=sys.stderr)

        show_progress(
            db, run_id, processed, len(todo), ok_count,
            error_count, started, final=True,
        )
        status = (
            "interrupted" if interrupted else
            "request_window_cap_reached" if cap_reached else
            "completed_with_errors" if error_count else "completed"
        )
        finish_run(db, run_id, status, ok_count, error_count)
        print(f"Completed: {ok_count} Place IDs resolved, {error_count} errors.")
    except sqlite3.Error as error:
        sys.exit(f"Database error: {error}")
    finally:
        db.close()


if __name__ == "__main__":
    main()
