"""Gemini chat tools for restaurant discovery and AHS inspection records."""
import json
import sqlite3
import urllib.error
import urllib.request

from google import genai
from google.genai import errors, types


MODEL = "gemini-3.5-flash-lite"
PLACES_SEARCH_URL = "https://places.googleapis.com/v1/places:searchText"
PLACES_FIELD_MASK = "places.id,places.displayName,places.formattedAddress"
SYSTEM_INSTRUCTION = """You help people discover Alberta restaurants using Google Places and
answer questions about Alberta Health Services inspection records.

For any request about cuisine, neighborhood/city, restaurant attributes, or restaurant
discovery, first call search_google_places with the discovery query. Then call
get_health_inspections using only place_id values returned by that search. Use actual
inspection data to rank candidates from cleanest to worst. Do not rank places without
inspection records as clean.

For questions purely about inspection records, use search_health_inspections directly.
Never write or execute SQL. Never invent inspection records, violations, dates, counts,
or Google Places matches. Clearly distinguish a place with no matched local inspection
record from a place with inspections and no violations. If records are unavailable, say
so. Base health-related claims only on tool results, and keep the answer concise."""


class ChatServiceError(Exception):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def _read_only_db(db_path):
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise ChatServiceError(500, "Could not open the inspection database") from exc
    con.row_factory = sqlite3.Row
    return con


def _has_table(con, table_name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (table_name,),
    ).fetchone() is not None


def _rank_key(record):
    has_inspections = record["inspection_count"] > 0
    return (
        not has_inspections,
        record["critical_violations"],
        record["non_critical_violations"],
        -record["inspection_count"],
    )


def _label_inspection_status(records):
    for record in records:
        record["inspection_status"] = (
            "inspection_records_available"
            if record["inspection_count"]
            else "no_inspection_records"
        )
    return records


def search_google_places(query, api_key):
    """Search Places Text Search and return only stable IDs and display fields."""
    if not api_key:
        raise ChatServiceError(503, "Google Places search is not configured")
    if not isinstance(query, str) or not query.strip():
        raise ChatServiceError(400, "A restaurant search query is required")
    if len(query) > 500:
        raise ChatServiceError(400, "Restaurant search query is too long")

    body = json.dumps({"textQuery": query.strip(), "pageSize": 12}).encode("utf-8")
    request = urllib.request.Request(
        PLACES_SEARCH_URL,
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-Goog-Api-Key": api_key,
            "X-Goog-FieldMask": PLACES_FIELD_MASK,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        raise ChatServiceError(
            502, f"Google Places search failed (HTTP {exc.code})"
        ) from exc
    except urllib.error.URLError as exc:
        raise ChatServiceError(502, "Could not reach Google Places") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ChatServiceError(502, "Google Places returned an invalid response") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("places", []), list):
        raise ChatServiceError(502, "Google Places returned an invalid response")
    places = []
    for place in payload.get("places", [])[:12]:
        if not isinstance(place, dict) or not isinstance(place.get("id"), str):
            continue
        display_name = place.get("displayName")
        places.append({
            "place_id": place["id"],
            "name": display_name.get("text", "") if isinstance(display_name, dict) else "",
            "address": place.get("formattedAddress", ""),
        })
    return {"places": places}


def _inspection_summaries(con, where_sql="", where_params=(), limit=15):
    rows = con.execute(f"""
        SELECT f.id AS facility_id, f.name, f.city, f.community,
               COUNT(DISTINCT i.id) AS inspection_count,
               COALESCE(SUM(CASE
                   WHEN UPPER(TRIM(COALESCE(v.critical, ''))) = 'YES' THEN 1
                   ELSE 0
               END), 0) AS critical_violations,
               COALESCE(SUM(CASE
                   WHEN v.id IS NOT NULL
                    AND UPPER(TRIM(COALESCE(v.critical, ''))) != 'YES' THEN 1
                   ELSE 0
               END), 0) AS non_critical_violations,
               MAX(i.inspection_date) AS most_recent_inspection
        FROM facilities f
        LEFT JOIN inspections i ON i.facility_id = f.id
        LEFT JOIN violations v ON v.inspection_id = i.id
        {where_sql}
        GROUP BY f.id
        ORDER BY CASE WHEN COUNT(DISTINCT i.id) > 0 THEN 0 ELSE 1 END,
                 critical_violations, non_critical_violations,
                 inspection_count DESC, most_recent_inspection DESC
        LIMIT ?
    """, (*where_params, limit)).fetchall()
    summaries = [dict(row) for row in rows]
    return sorted(summaries, key=_rank_key)


def get_health_inspections(place_ids, db_path):
    """Look up inspection summaries only for saved AHS-to-Places ID matches."""
    if not isinstance(place_ids, list) or not place_ids:
        return {"matches": [], "unmatched_place_ids": []}
    ids = list(dict.fromkeys(
        item for item in place_ids if isinstance(item, str) and item.strip()
    ))[:15]
    if not ids:
        return {"matches": [], "unmatched_place_ids": []}

    con = _read_only_db(db_path)
    try:
        if not _has_table(con, "google_places"):
            return {"matches": [], "unmatched_place_ids": ids}
        marks = ",".join("?" for _ in ids)
        matches = con.execute(f"""
            SELECT gp.place_id, f.id AS facility_id, f.name, f.city, f.community,
                   COUNT(DISTINCT i.id) AS inspection_count,
                   COALESCE(SUM(CASE
                       WHEN UPPER(TRIM(COALESCE(v.critical, ''))) = 'YES' THEN 1
                       ELSE 0
                   END), 0) AS critical_violations,
                   COALESCE(SUM(CASE
                       WHEN v.id IS NOT NULL
                        AND UPPER(TRIM(COALESCE(v.critical, ''))) != 'YES' THEN 1
                       ELSE 0
                   END), 0) AS non_critical_violations,
                   MAX(i.inspection_date) AS most_recent_inspection
            FROM google_places gp
            JOIN facilities f ON f.id = gp.facilityId
            LEFT JOIN inspections i ON i.facility_id = f.id
            LEFT JOIN violations v ON v.inspection_id = i.id
            WHERE gp.place_id IN ({marks})
            GROUP BY gp.place_id, f.id
        """, ids).fetchall()
        summaries = [dict(row) for row in matches]
        summaries.sort(
            key=lambda row: row["most_recent_inspection"] or "",
            reverse=True,
        )
        summaries.sort(key=_rank_key)
        _label_inspection_status(summaries)
        matched_ids = {row["place_id"] for row in summaries}
        return {
            "matches": summaries,
            "unmatched_place_ids": [place_id for place_id in ids if place_id not in matched_ids],
        }
    except sqlite3.Error as exc:
        raise ChatServiceError(500, "Could not read inspection records") from exc
    finally:
        con.close()


def search_health_inspections(city=None, name=None, limit=10, db_path=None):
    """Search local facility records by city/community and/or facility name."""
    if not isinstance(limit, int) or isinstance(limit, bool):
        limit = 10
    limit = min(max(limit, 1), 15)
    predicates = []
    params = []
    for value, columns in (
        (city, ("f.city", "f.community")),
        (name, ("f.name",)),
    ):
        if value is None:
            continue
        if not isinstance(value, str) or not value.strip() or len(value) > 120:
            raise ChatServiceError(400, "Invalid facility search filter")
        escaped = value.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        predicates.append(
            "(" + " OR ".join(f"{column} LIKE ? ESCAPE '\\'" for column in columns) + ")"
        )
        params.extend([f"%{escaped}%"] * len(columns))
    where_sql = f"WHERE {' AND '.join(predicates)}" if predicates else ""

    con = _read_only_db(db_path)
    try:
        results = _inspection_summaries(con, where_sql, params, limit)
        results.sort(
            key=lambda row: row["most_recent_inspection"] or "",
            reverse=True,
        )
        results.sort(key=_rank_key)
        _label_inspection_status(results)
        if not results:
            return {"results": []}

        facility_ids = [record["facility_id"] for record in results]
        marks = ",".join("?" for _ in facility_ids)
        violations = con.execute(f"""
            SELECT i.facility_id, i.inspection_date, v.category, v.critical,
                   v.status, v.question, v.inspector_comment
            FROM inspections i
            JOIN violations v ON v.inspection_id = i.id
            WHERE i.facility_id IN ({marks})
            ORDER BY i.facility_id, i.inspection_date DESC, v.id DESC
        """, facility_ids).fetchall()
        recent_by_facility = {}
        for row in violations:
            recent = recent_by_facility.setdefault(row["facility_id"], [])
            if len(recent) < 3:
                recent.append(dict(row))
        for record in results:
            record["recent_violations"] = recent_by_facility.get(record["facility_id"], [])
        return {"results": results}
    except sqlite3.Error as exc:
        raise ChatServiceError(500, "Could not read inspection records") from exc
    finally:
        con.close()


def _function_declarations():
    string = types.Schema(type=types.Type.STRING)
    integer = types.Schema(type=types.Type.INTEGER)
    return [
        types.FunctionDeclaration(
            name="search_google_places",
            description="Search Google Places for restaurant candidates. Always call this first for restaurant discovery, cuisines, locations, or attributes.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={"query": string},
                required=["query"],
            ),
        ),
        types.FunctionDeclaration(
            name="get_health_inspections",
            description="Get local inspection summaries for Google place IDs returned by search_google_places.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "place_ids": types.Schema(
                        type=types.Type.ARRAY,
                        items=types.Schema(type=types.Type.STRING),
                    ),
                },
                required=["place_ids"],
            ),
        ),
        types.FunctionDeclaration(
            name="search_health_inspections",
            description="Search local AHS inspection records directly for health-only questions, optionally filtering by city/community and facility name.",
            parameters=types.Schema(
                type=types.Type.OBJECT,
                properties={
                    "city": string,
                    "name": string,
                    "limit": integer,
                },
            ),
        ),
    ]


def generate_chat_reply(messages, gemini_api_key, places_api_key, db_path):
    if not gemini_api_key:
        raise ChatServiceError(503, "Gemini chat is not configured")
    client = genai.Client(api_key=gemini_api_key)
    contents = [
        types.Content(role=message["role"], parts=[types.Part(text=message["content"])])
        for message in messages
    ]
    tools = [types.Tool(function_declarations=_function_declarations())]
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_INSTRUCTION,
        tools=tools,
        max_output_tokens=700,
        automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
    )

    searched_place_ids = set()
    for _ in range(6):
        try:
            response = client.models.generate_content(
                model=MODEL,
                contents=contents,
                config=config,
            )
        except errors.APIError as exc:
            raise ChatServiceError(502, "Gemini could not complete the chat request") from exc

        if not response.candidates or not response.candidates[0].content:
            raise ChatServiceError(502, "Gemini returned an empty chat response")
        model_content = response.candidates[0].content
        function_parts = [
            part for part in model_content.parts or []
            if getattr(part, "function_call", None)
        ]
        if not function_parts:
            reply = response.text
            if not reply:
                raise ChatServiceError(502, "Gemini returned an empty chat response")
            return reply

        contents.append(model_content)
        for part in function_parts:
            call = part.function_call
            args = dict(call.args or {})
            if call.name == "search_google_places":
                result = search_google_places(args.get("query"), places_api_key)
                searched_place_ids = {
                    place["place_id"] for place in result["places"]
                }
            elif call.name == "get_health_inspections":
                requested_ids = args.get("place_ids", [])
                if (
                    not isinstance(requested_ids, list)
                    or not all(isinstance(place_id, str) for place_id in requested_ids)
                    or not set(requested_ids).issubset(searched_place_ids)
                ):
                    result = {
                        "matches": [],
                        "unmatched_place_ids": [],
                        "error": "Call search_google_places first and use only its returned place_id values.",
                    }
                else:
                    result = get_health_inspections(requested_ids, db_path)
            elif call.name == "search_health_inspections":
                result = search_health_inspections(
                    city=args.get("city"),
                    name=args.get("name"),
                    limit=args.get("limit", 10),
                    db_path=db_path,
                )
            else:
                raise ChatServiceError(502, "Gemini requested an unsupported tool")
            contents.append(types.Content(
                role="tool",
                parts=[types.Part.from_function_response(
                    name=call.name,
                    response={"result": result},
                )],
            ))
    raise ChatServiceError(502, "Gemini exceeded the chat tool-call limit")
