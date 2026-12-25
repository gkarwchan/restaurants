"""
Map web app for the AHS inspection data.

Run:
  cd web
  export GOOGLE_MAPS_BROWSER_KEY=...     # key with the Maps JavaScript API enabled
  export AHS_DB=../ahs.db                # optional, this is the default
  uvicorn app:app --reload --port 8000
"""
import json
import logging
import os
import sqlite3
from contextlib import asynccontextmanager
from typing import Literal, Optional
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import structlog
from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, Response
from fastapi.staticfiles import StaticFiles
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry import _logs
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from pydantic import BaseModel, Field, model_validator

if __package__:
    from .chat_agent import ChatServiceError, generate_chat_reply
else:
    from chat_agent import ChatServiceError, generate_chat_reply

HERE = Path(__file__).resolve().parent
DB_PATH = os.environ.get("AHS_DB", str(HERE.parent / "ahs.db"))
MAPS_KEY = os.environ.get("GOOGLE_MAPS_BROWSER_KEY", "")
MAP_ID = os.environ.get("GOOGLE_MAPS_MAP_ID", "DEMO_MAP_ID")  # DEMO_MAP_ID is fine for development
PLACES_KEY = os.environ.get("GOOGLE_MAPS_API_KEY") or os.environ.get(
    "GOOGLE_GEOCODING_API_KEY", ""
)
GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "")
PLACES_BASE_URL = "https://places.googleapis.com/v1"


def otel_log_processor(otel_logger):
    severity_numbers = {
        "debug": _logs.SeverityNumber.DEBUG,
        "info": _logs.SeverityNumber.INFO,
        "warning": _logs.SeverityNumber.WARN,
        "error": _logs.SeverityNumber.ERROR,
        "critical": _logs.SeverityNumber.FATAL,
    }

    def emit(_logger, method_name, event_dict):
        if otel_logger:
            event = str(event_dict.get("event", method_name))
            level = method_name.lower()
            if level == "exception":
                level = "error"
                event_dict["level"] = level
            excluded = {"event", "level", "timestamp"}
            attributes = {
                key: value for key, value in event_dict.items()
                if key not in excluded and value is not None
            }
            otel_logger.emit(
                body=event,
                attributes=attributes,
                severity_text=level.upper(),
                severity_number=severity_numbers.get(
                    level, _logs.SeverityNumber.INFO
                ),
                event_name=event,
            )
        return event_dict

    return emit


def configure_logging():
    otel_provider = None
    otel_logger = None
    if (os.environ.get("OTEL_EXPORTER_OTLP_LOGS_ENDPOINT")
            or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")):
        otel_provider = LoggerProvider(
            resource=Resource.create({
                "service.name": os.environ.get("OTEL_SERVICE_NAME", "restaurants-web")
            })
        )
        otel_provider.add_log_record_processor(
            BatchLogRecordProcessor(OTLPLogExporter())
        )
        otel_logger = otel_provider.get_logger("restaurants-web")

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            otel_log_processor(otel_logger),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[
            structlog.stdlib.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
        ],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(),
        ],
    )
    app_logger = logging.getLogger(__name__)
    app_logger.setLevel(logging.INFO)
    app_logger.propagate = False

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    app_logger.addHandler(console_handler)

    return structlog.get_logger(__name__), otel_provider


logger, otel_provider = configure_logging()


@asynccontextmanager
async def lifespan(_app):
    yield
    if otel_provider:
        otel_provider.shutdown()


app = FastAPI(title="AHS Inspections Map", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=1000)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")


@app.middleware("http")
async def log_request_errors(request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        logger.exception(
            "Unhandled application error",
            http_method=request.method,
            http_path=request.url.path,
        )
        raise

    if response.status_code >= 500:
        log = logger.error
    elif response.status_code >= 400:
        log = logger.warning
    else:
        return response

    log(
        "Application request returned an error",
        http_method=request.method,
        http_path=request.url.path,
        status_code=response.status_code,
    )
    return response


class ClientLog(BaseModel):
    event: Literal[
        "places_details_loaded",
        "places_details_failed",
        "places_photo_failed",
    ]
    facility_id: str = Field(min_length=1, max_length=128)
    status: Optional[int] = Field(default=None, ge=100, le=599)
    message: Optional[str] = Field(default=None, max_length=500)


class ChatMessage(BaseModel):
    role: Literal["user", "model"]
    content: str = Field(min_length=1, max_length=2000)


class ChatRequest(BaseModel):
    messages: list[ChatMessage] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_conversation(self):
        if self.messages[-1].role != "user":
            raise ValueError("The last chat message must be from the user")
        if sum(len(message.content) for message in self.messages) > 8000:
            raise ValueError("Chat history is too long")
        return self


def connect():
    if not os.path.exists(DB_PATH):
        raise HTTPException(500, f"Database not found: {DB_PATH}")
    con = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def has_table(con, name):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def place_id_for_facility(con, facility_id):
    if not has_table(con, "google_places"):
        raise HTTPException(404, "No Google Place match is available for this facility")
    row = con.execute(
        "SELECT place_id FROM google_places WHERE facilityId = ?", (facility_id,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "Facility not found")
    if not row["place_id"]:
        raise HTTPException(404, "No Google Place match is available for this facility")
    return row["place_id"]


def google_error_diagnostics(error):
    details = error.get("details")
    if not isinstance(details, list):
        return [], [], []

    reasons = []
    services = []
    consumers = []
    for detail in details:
        if not isinstance(detail, dict):
            continue
        reason = detail.get("reason")
        if isinstance(reason, str):
            reasons.append(reason)
        metadata = detail.get("metadata")
        if isinstance(metadata, dict):
            for key, values in (("service", services), ("consumer", consumers)):
                value = metadata.get(key)
                if isinstance(value, str):
                    values.append(value)
    return sorted(set(reasons)), sorted(set(services)), sorted(set(consumers))


def places_request(url, field_mask=None):
    if not PLACES_KEY:
        logger.error(
            "Google Places request skipped",
            reason="server_api_key_not_configured",
        )
        raise HTTPException(503, "Google Places is not configured on this server")
    headers = {"X-Goog-Api-Key": PLACES_KEY}
    if field_mask:
        headers["X-Goog-FieldMask"] = field_mask
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=15) as response:
            result = response.read(), response.headers.get_content_type()
            logger.info("Google Places request succeeded", service="places.googleapis.com")
            return result
    except urllib.error.HTTPError as exc:
        google_error = {}
        try:
            payload = json.loads(exc.read())
            error = payload.get("error", {}) if isinstance(payload, dict) else {}
            google_error = error if isinstance(error, dict) else {}
        except (UnicodeDecodeError, json.JSONDecodeError, AttributeError, OSError):
            pass
        message = google_error.get("message")
        google_status = google_error.get("status")
        reasons, services, consumers = google_error_diagnostics(google_error)
        detail = f"Google Places returned HTTP {exc.code}"
        if isinstance(message, str) and message:
            detail += f": {message}"
        logger.error(
            "Google Places request failed",
            status_code=exc.code,
            google_message=message,
            google_status=google_status,
            google_reasons=reasons,
            google_services=services,
            google_consumers=consumers,
        )
        raise HTTPException(502, detail) from exc
    except urllib.error.URLError as exc:
        logger.error("Could not reach Google Places", reason=str(exc.reason))
        raise HTTPException(
            502, "Could not reach Google Places; check server network connectivity"
        ) from exc


@app.get("/")
def index():
    return FileResponse(HERE / "static" / "index.html")


@app.get("/config.js")
def config():
    cfg = {"mapsKey": MAPS_KEY, "mapId": MAP_ID}
    return Response(f"window.APP_CONFIG = {json.dumps(cfg)};", media_type="application/javascript")


@app.post("/api/client-logs", status_code=204)
def client_log(entry: ClientLog):
    logger.info(
        "Browser client event",
        client_event=entry.event,
        facility_id=entry.facility_id,
        client_status=entry.status,
        client_message=entry.message,
    )
    return Response(status_code=204)


@app.post("/api/chat")
def chat(request: ChatRequest):
    try:
        reply = generate_chat_reply(
            messages=[message.model_dump() for message in request.messages],
            gemini_api_key=GEMINI_KEY,
            places_api_key=PLACES_KEY,
            db_path=DB_PATH,
            app_logger=logger,
        )
    except ChatServiceError as exc:
        logger.exception(
            "Chat request failed",
            status_code=exc.status_code,
            error=str(exc),
        )
        raise HTTPException(exc.status_code, str(exc)) from exc
    return {"reply": reply}


# Fields for /api/facilities, sent as compact arrays (25k facilities).
FACILITY_FIELDS = ["id", "name", "type", "lat", "lng", "city", "lastInspection",
                   "latestViolations", "latestCritical", "totalViolations", "totalCritical", "inspections",
                   "hasPlaceInfo"]


@app.get("/api/facilities")
def facilities():
    con = connect()
    try:
        total = con.execute("SELECT COUNT(*) FROM facilities").fetchone()[0]
        if not has_table(con, "geocodes"):
            return {"fields": FACILITY_FIELDS, "rows": [], "total": total, "unmapped": total}
        place_info = (
            "EXISTS (SELECT 1 FROM google_places gp "
            "WHERE gp.facilityId = f.id AND gp.place_id IS NOT NULL)"
            if has_table(con, "google_places") else "0"
        )
        rows = con.execute(f"""
            WITH latest AS (
                SELECT facility_id, id
                FROM (
                    SELECT facility_id, id,
                           ROW_NUMBER() OVER (
                               PARTITION BY facility_id
                               ORDER BY inspection_date DESC, id DESC
                           ) AS rn
                    FROM inspections
                )
                WHERE rn = 1
            ),
            vcount AS (
                SELECT inspection_id, COUNT(*) AS n, SUM(critical = 'Yes') AS crit
                FROM violations GROUP BY inspection_id
            ),
            totals AS (
                SELECT i.facility_id, COUNT(DISTINCT i.id) AS inspections,
                       COALESCE(SUM(vc.n), 0) AS n, COALESCE(SUM(vc.crit), 0) AS crit
                FROM inspections i LEFT JOIN vcount vc ON vc.inspection_id = i.id
                GROUP BY i.facility_id
            )
            SELECT f.id, f.name, f.facility_group AS type, g.lat, g.lng, f.city, f.last_inspection_date,
                   COALESCE(lv.n, 0), COALESCE(lv.crit, 0),
                   COALESCE(t.n, 0), COALESCE(t.crit, 0), COALESCE(t.inspections, 0),
                   {place_info} AS hasPlaceInfo
            FROM facilities f
            JOIN geocodes g ON g.address = f.address
                           AND g.status = 'OK'
                           AND g.lat IS NOT NULL
                           AND g.lng IS NOT NULL
            LEFT JOIN latest l ON l.facility_id = f.id
            LEFT JOIN vcount lv ON lv.inspection_id = l.id
            LEFT JOIN totals t ON t.facility_id = f.id
        """).fetchall()
        return {"fields": FACILITY_FIELDS, "rows": [list(r) for r in rows],
                "total": total, "unmapped": total - len(rows)}
    finally:
        con.close()


@app.get("/api/facilities/{facility_id}")
def facility(facility_id: str):
    con = connect()
    try:
        f = con.execute("""
            SELECT id, name, facility_group, area, community, address, address_line1, city,
                   postal_code, last_inspection_date, detail_url, inspections_fetched_at
            FROM facilities WHERE id = ?""", (facility_id,)).fetchone()
        if not f:
            raise HTTPException(404, "Facility not found")
        place_id = None
        if has_table(con, "google_places"):
            place = con.execute(
                "SELECT place_id FROM google_places WHERE facilityId = ?", (facility_id,)
            ).fetchone()
            place_id = place["place_id"] if place else None
        inspections = [dict(r) for r in con.execute("""
            SELECT id, inspection_number, inspection_date, inspection_type, action_taken
            FROM inspections WHERE facility_id = ? ORDER BY inspection_date DESC""", (facility_id,))]
        by_id = {i["id"]: i for i in inspections}
        for i in inspections:
            i["violations"] = []
        if inspections:
            marks = ",".join("?" * len(inspections))
            for v in con.execute(f"""
                SELECT id, inspection_id, category, question, critical, status, comments, inspector_comment
                FROM violations WHERE inspection_id IN ({marks})
                ORDER BY critical = 'Yes' DESC, category""", list(by_id)):
                by_id[v["inspection_id"]]["violations"].append(dict(v))
        return {**dict(f), "place_id": place_id, "inspections": inspections}
    finally:
        con.close()


@app.get("/api/facilities/{facility_id}/place")
def facility_place(facility_id: str):
    con = connect()
    try:
        place_id = place_id_for_facility(con, facility_id)
    finally:
        con.close()

    encoded_id = urllib.parse.quote(place_id, safe="")
    url = f"{PLACES_BASE_URL}/places/{encoded_id}"
    field_mask = (
        "displayName,formattedAddress,rating,userRatingCount,websiteUri,"
        "nationalPhoneNumber,googleMapsUri,types,photos"
    )
    body, _ = places_request(url, field_mask)
    try:
        place = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(502, "Google Places returned an invalid response") from exc
    if not isinstance(place, dict):
        raise HTTPException(502, "Google Places returned an invalid response")

    photos = place.get("photos") or []
    photo = photos[0] if photos else None
    place.pop("photos", None)
    place["photo_url"] = (
        f"/api/facilities/{urllib.parse.quote(facility_id, safe='')}/place/photo"
        f"?photo_name={urllib.parse.quote(photo['name'], safe='')}"
        if photo and photo.get("name") else None
    )
    place["photo_attributions"] = photo.get("authorAttributions", []) if photo else []
    return place


@app.get("/api/facilities/{facility_id}/place/photo")
def facility_place_photo(facility_id: str, photo_name: str):
    con = connect()
    try:
        place_id = place_id_for_facility(con, facility_id)
    finally:
        con.close()

    photo_parts = photo_name.split("/")
    if (len(photo_parts) != 4 or photo_parts[:3] != ["places", place_id, "photos"]
            or not photo_parts[3]
            or not all(char.isalnum() or char in "_-" for char in photo_parts[3])):
        raise HTTPException(400, "Invalid Google Place photo")
    url = (
        f"{PLACES_BASE_URL}/{urllib.parse.quote(photo_name, safe='/')}/media"
        f"?maxWidthPx=1000&key={urllib.parse.quote(PLACES_KEY, safe='')}"
    )
    body, media_type = places_request(url)
    return Response(
        content=body,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )
