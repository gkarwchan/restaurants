import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from web import app as web_app
from web import chat_agent
from google.genai import types


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        return self.body


class ChatAgentTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "chat.db"
        with sqlite3.connect(self.db_path) as db:
            db.executescript("""
                CREATE TABLE facilities (
                    id TEXT PRIMARY KEY, name TEXT, city TEXT, community TEXT
                );
                INSERT INTO facilities VALUES
                    ('f1', 'Cafe One', 'Calgary', 'Downtown'),
                    ('f2', 'Cafe Two', 'Calgary', 'Beltline'),
                    ('f3', 'Cafe Three', 'Edmonton', 'Central');
                CREATE TABLE google_places (facilityId TEXT, place_id TEXT);
                INSERT INTO google_places VALUES
                    ('f1', 'place-1'), ('f2', 'place-2'), ('f3', 'place-3');
                CREATE TABLE inspections (
                    id TEXT PRIMARY KEY, facility_id TEXT, inspection_date TEXT
                );
                INSERT INTO inspections VALUES
                    ('i1', 'f1', '2025-01-01'),
                    ('i2', 'f1', '2026-01-01'),
                    ('i3', 'f2', '2026-02-01');
                CREATE TABLE violations (
                    id TEXT PRIMARY KEY, inspection_id TEXT, category TEXT,
                    critical TEXT, status TEXT, question TEXT, inspector_comment TEXT
                );
                INSERT INTO violations VALUES
                    ('v1', 'i1', 'Sanitation', 'Yes', 'Corrected', 'Question', 'Comment'),
                    ('v2', 'i2', 'Storage', 'No', 'Corrected', 'Question 2', 'Comment 2');
            """)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_places_search_uses_minimal_mask_and_returns_compact_candidates(self):
        payload = {
            "places": [
                {
                    "id": "place-1",
                    "displayName": {"text": "Cafe One"},
                    "formattedAddress": "1 Main St, Calgary",
                    "rating": 4.9,
                },
            ],
        }
        with patch(
            "web.chat_agent.urllib.request.urlopen",
            return_value=FakeResponse(json.dumps(payload).encode()),
        ) as urlopen:
            result = chat_agent.search_google_places("cafe in Calgary", "places-key")

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, chat_agent.PLACES_SEARCH_URL)
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            request.get_header("X-goog-fieldmask"),
            "places.id,places.displayName,places.formattedAddress",
        )
        self.assertEqual(json.loads(request.data)["pageSize"], 12)
        self.assertEqual(result["places"], [{
            "place_id": "place-1",
            "name": "Cafe One",
            "address": "1 Main St, Calgary",
        }])

    def test_place_id_lookup_ranks_actual_records_and_reports_unmatched_ids(self):
        result = chat_agent.get_health_inspections(
            ["place-1", "place-2", "place-3", "not-linked"], str(self.db_path)
        )

        self.assertEqual(
            [row["place_id"] for row in result["matches"]],
            ["place-2", "place-1", "place-3"],
        )
        clean, cafe, no_inspection = result["matches"]
        self.assertEqual(clean["inspection_count"], 1)
        self.assertEqual(clean["critical_violations"], 0)
        self.assertEqual(clean["non_critical_violations"], 0)
        self.assertEqual(clean["inspection_status"], "inspection_records_available")
        self.assertEqual(cafe["inspection_count"], 2)
        self.assertEqual(cafe["critical_violations"], 1)
        self.assertEqual(cafe["non_critical_violations"], 1)
        self.assertEqual(cafe["most_recent_inspection"], "2026-01-01")
        self.assertEqual(no_inspection["inspection_status"], "no_inspection_records")
        self.assertEqual(result["unmatched_place_ids"], ["not-linked"])

    def test_health_only_search_filters_locally_and_includes_recent_violations(self):
        result = chat_agent.search_health_inspections(
            city="Calgary", name="Cafe One", db_path=str(self.db_path)
        )

        self.assertEqual(len(result["results"]), 1)
        record = result["results"][0]
        self.assertEqual(record["facility_id"], "f1")
        self.assertEqual(record["most_recent_inspection"], "2026-01-01")
        self.assertEqual(
            [violation["category"] for violation in record["recent_violations"]],
            ["Storage", "Sanitation"],
        )

    def test_tool_declarations_keep_search_and_health_queries_separate(self):
        declarations = chat_agent._function_declarations()

        self.assertEqual(
            [declaration.name for declaration in declarations],
            [
                "search_google_places",
                "get_health_inspections",
                "search_health_inspections",
            ],
        )

    def test_function_call_flow_searches_places_before_lookup(self):
        tool_responses = [
            SimpleNamespace(
                candidates=[SimpleNamespace(content=types.Content(
                    role="model",
                    parts=[types.Part.from_function_call(
                        name="search_google_places",
                        args={"query": "Vietnamese in Calgary"},
                    )],
                ))],
                text=None,
            ),
            SimpleNamespace(
                candidates=[SimpleNamespace(content=types.Content(
                    role="model",
                    parts=[types.Part.from_function_call(
                        name="get_health_inspections",
                        args={"place_ids": ["returned-place-id"]},
                    )],
                ))],
                text=None,
            ),
            SimpleNamespace(
                candidates=[SimpleNamespace(content=types.Content(
                    role="model",
                    parts=[types.Part(text="Cafe One has the cleanest available record.")],
                ))],
                text="Cafe One has the cleanest available record.",
            ),
        ]
        client = SimpleNamespace(
            models=SimpleNamespace(
                generate_content=Mock(side_effect=tool_responses)
            )
        )
        with (
            patch.object(chat_agent.genai, "Client", return_value=client),
            patch.object(
                chat_agent,
                "search_google_places",
                return_value={"places": [{"place_id": "returned-place-id"}]},
            ) as places_search,
            patch.object(
                chat_agent,
                "get_health_inspections",
                return_value={"matches": [], "unmatched_place_ids": []},
            ) as inspections,
        ):
            reply = chat_agent.generate_chat_reply(
                [{"role": "user", "content": "Best Vietnamese restaurant in Calgary?"}],
                "gemini-key",
                "places-key",
                str(self.db_path),
            )

        self.assertIn("cleanest available record", reply)
        places_search.assert_called_once_with("Vietnamese in Calgary", "places-key")
        inspections.assert_called_once_with(["returned-place-id"], str(self.db_path))
        self.assertEqual(client.models.generate_content.call_count, 3)
        self.assertEqual(
            client.models.generate_content.call_args_list[0].kwargs["model"],
            "gemini-3.5-flash-lite",
        )

    def test_chat_endpoint_passes_bounded_messages_to_agent(self):
        with (
            patch.object(web_app, "GEMINI_KEY", "test-gemini-key"),
            patch.object(web_app, "PLACES_KEY", "test-places-key"),
            patch.object(web_app, "DB_PATH", str(self.db_path)),
            patch.object(web_app, "generate_chat_reply", return_value="Verified answer.") as reply,
            TestClient(web_app.app) as client,
        ):
            response = client.post(
                "/api/chat",
                json={"messages": [{"role": "user", "content": "Cleanest in Calgary?"}]},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"reply": "Verified answer."})
        reply.assert_called_once_with(
            messages=[{"role": "user", "content": "Cleanest in Calgary?"}],
            gemini_api_key="test-gemini-key",
            places_api_key="test-places-key",
            db_path=str(self.db_path),
        )


if __name__ == "__main__":
    unittest.main()
