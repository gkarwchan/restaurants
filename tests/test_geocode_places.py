import json
import sqlite3
import unittest
from unittest.mock import patch

import geocode_places
from geocode import ensure_schema


class PlacesGeocodeTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.execute("""
            CREATE TABLE facilities (
                id TEXT PRIMARY KEY,
                address TEXT
            )
        """)
        self.db.execute("""
            CREATE TABLE google_places (
                facilityId TEXT PRIMARY KEY,
                place_id TEXT
            )
        """)
        self.db.executemany(
            "INSERT INTO facilities VALUES (?, ?)",
            [
                ("f1", "1 Main St, Calgary"),
                ("f2", "2 Main St, Calgary"),
                ("f3", "3 Main St, Calgary"),
                ("f4", "4 Main St, Calgary"),
            ],
        )
        self.db.executemany(
            "INSERT INTO google_places VALUES (?, ?)",
            [
                ("f1", "place-shared"),
                ("f2", "place-shared"),
                ("f3", "place-old"),
                ("f4", "place-a"),
            ],
        )
        ensure_schema(self.db)
        geocode_places.ensure_places_schema(self.db)

    def tearDown(self):
        self.db.close()

    def test_pending_places_skip_mapped_and_ambiguous_addresses(self):
        self.db.execute("""
            INSERT INTO geocodes (address, lat, lng, status, geocoded_at, source)
            VALUES ('3 Main St, Calgary', 51, -114, 'OK', '2026-01-01', 'google')
        """)
        self.db.execute("""
            INSERT INTO geocodes (address, lat, lng, status, geocoded_at, source)
            VALUES ('2 Main St, Calgary', NULL, NULL, 'ZERO_RESULTS', '2026-01-01', 'google')
        """)
        self.db.execute("""
            INSERT INTO facilities VALUES ('f5', '4 Main St, Calgary')
        """)
        self.db.execute("""
            INSERT INTO google_places VALUES ('f5', 'place-b')
        """)
        self.db.commit()

        places, ambiguous = geocode_places.pending_places(self.db)

        self.assertEqual(places, {
            "place-shared": ["1 Main St, Calgary", "2 Main St, Calgary"],
        })
        self.assertEqual(ambiguous, {"4 Main St, Calgary"})

    @patch("geocode_places.urllib.request.urlopen")
    def test_place_details_returns_address_and_coordinates(self, urlopen):
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps({
            "formattedAddress": "1 Main St, Calgary, AB",
            "location": {"latitude": 51.0, "longitude": -114.0},
        }).encode()
        urlopen.return_value = response

        geocoder = geocode_places.PlacesGeocoder("test-key", 90, lambda _: None)
        result = geocoder.geocode("place/id")

        self.assertEqual(result, ("1 Main St, Calgary, AB", 51.0, -114.0))
        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://places.googleapis.com/v1/places/place%2Fid",
        )
        self.assertEqual(request.get_header("X-goog-fieldmask"), "formattedAddress,location")
        self.assertEqual(request.get_header("X-goog-api-key"), "test-key")

    def test_request_reservation_enforces_rolling_cap(self):
        with self.db:
            run_id = self.db.execute("""
                INSERT INTO places_geocode_runs (started_at, status)
                VALUES ('2026-12-25T00:00:00+00:00', 'running')
            """).lastrowid

        with patch.object(geocode_places, "REQUEST_WINDOW_LIMIT", 1):
            geocode_places.reserve_request(self.db, run_id, "place-one")
            with self.assertRaises(geocode_places.RequestWindowLimit):
                geocode_places.reserve_request(self.db, run_id, "place-two")

        self.assertEqual(geocode_places.requests_in_window(self.db), 1)
        self.assertEqual(
            self.db.execute(
                "SELECT api_requests FROM places_geocode_runs WHERE id = ?", (run_id,)
            ).fetchone()[0],
            1,
        )

    def test_saves_place_coordinates_without_overwriting_existing_geocode(self):
        self.db.execute("""
            INSERT INTO geocodes
                (address, lat, lng, status, geocoded_at, source)
            VALUES ('1 Main St, Calgary', 50, -113, 'OK', '2026-01-01', 'google')
        """)
        self.db.execute("""
            INSERT INTO geocodes
                (address, lat, lng, status, geocoded_at, source)
            VALUES ('2 Main St, Calgary', NULL, NULL, 'ZERO_RESULTS', '2026-01-01', 'google')
        """)

        geocode_places.save_geocode(
            self.db,
            "place-shared",
            ["1 Main St, Calgary", "2 Main St, Calgary"],
            "1 Main St, Calgary, AB",
            51,
            -114,
        )

        rows = self.db.execute("""
            SELECT address, lat, lng, place_id, formatted_address, source
            FROM geocodes ORDER BY address
        """).fetchall()
        self.assertEqual(rows, [
            ("1 Main St, Calgary", 50.0, -113.0, None, None, "google"),
            ("2 Main St, Calgary", 51.0, -114.0, "place-shared",
             "1 Main St, Calgary, AB", "google_places"),
        ])


if __name__ == "__main__":
    unittest.main()
