import argparse
import json
from dataclasses import asdict
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from threading import Lock

from fia.actions import ApprovalError, DelayConfirmation, TripSession
from fia.contracts import ClarificationRequired, RequestError, VerifiedPlan, clock_time
from fia.data import TripData, load_lisbon
from fia.llm import TextParser
from fia.llm.parley import ParleyParser, ParleySettings
from fia.pipeline import ItineraryPipeline


FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
}
SESSION_COOKIE = "fia_session"
MAX_BODY_BYTES = 24_576
POST_PATHS = {"/api/plan", "/api/repair", "/api/approve"}


def _text(payload: dict, key: str, default: str | None = None) -> str:
    value = payload.get(key, default)
    if not isinstance(value, str):
        raise RequestError(f"Expected text for {key}.")
    return value


def _itinerary_payload(itinerary: VerifiedPlan, data: TripData) -> dict:
    return {
        "stops": [
            {
                "name": data.places[stop.place_id].name,
                "area": data.places[stop.place_id].area,
                "outdoor": data.places[stop.place_id].outdoor,
                "day": stop.day.isoformat(),
                "start": clock_time(stop.start),
                "end": clock_time(stop.end),
                "must_do": stop.place_id in itinerary.must_do_ids,
                "pinned": stop.pinned,
            }
            for stop in itinerary.plan.stops
        ],
        "notices": [asdict(notice) for notice in itinerary.notices],
        "delay_minutes": itinerary.delay_minutes,
        "changes": [
            {
                "name": data.places[change.before.place_id].name,
                "day": change.before.day.isoformat(),
                "before": [clock_time(change.before.start), clock_time(change.before.end)],
                "after": [clock_time(change.after.start), clock_time(change.after.end)],
            }
            for change in itinerary.changes
        ],
    }


def _state(session: TripSession) -> dict:
    data = session.pipeline.data
    draft = session.draft
    return {
        "parser_mode": "parley" if isinstance(session.pipeline.parser, ParleyParser) else "offline",
        "fixture": {
            "city": data.city,
            "timezone": data.timezone,
            "days": [day.isoformat() for day in sorted(data.days)],
            "clock": {"day": data.clock.day.isoformat(), "time": clock_time(data.clock.minute)},
            "wishlist": data.sample_wishlist,
            "must_do": data.sample_must_do,
            "delay": data.sample_delay,
        },
        "approved": _itinerary_payload(session.approved, data) if session.approved else None,
        "draft": {"id": draft.id, "itinerary": _itinerary_payload(draft.itinerary, data)} if draft else None,
    }


class WebSession:
    def __init__(self, pipeline: ItineraryPipeline) -> None:
        self.trip = TripSession(pipeline)
        self.lock = Lock()


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port: int, data: TripData | None = None, *, parser: TextParser | None = None) -> None:
        self.pipeline = ItineraryPipeline(data if data is not None else load_lisbon(), parser=parser)
        self.sessions: dict[str, WebSession] = {}
        self.sessions_lock = Lock()
        super().__init__(("127.0.0.1", port), DemoHandler)

    def session(self, session_id: str) -> tuple[WebSession, str | None]:
        with self.sessions_lock:
            existing = self.sessions.get(session_id)
            if existing is not None:
                return existing, None
            new_id = token_urlsafe(24)
            record = WebSession(self.pipeline)
            self.sessions[new_id] = record
            return record, f"{SESSION_COOKIE}={new_id}; Path=/; HttpOnly; SameSite=Strict"


class DemoHandler(BaseHTTPRequestHandler):
    server: DemoServer

    def do_GET(self) -> None:
        if not self._local_host():
            return
        path = self.path.partition("?")[0]
        if path in STATIC_FILES:
            name, content_type = STATIC_FILES[path]
            self._respond(HTTPStatus.OK, (FRONTEND / name).read_bytes(), content_type)
        elif path == "/api/session":
            record, cookie = self._session()
            with record.lock:
                self._json(HTTPStatus.OK, {"state": _state(record.trip)}, cookie)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"message": "Page not found."})

    def do_POST(self) -> None:
        if not self._local_host():
            return
        path = self.path.partition("?")[0]
        if path not in POST_PATHS:
            self._json(HTTPStatus.NOT_FOUND, {"message": "Action not found."})
            return
        origin = self.headers.get("Origin")
        if origin and origin != f"http://{self.headers['Host']}":
            self._json(HTTPStatus.FORBIDDEN, {"message": "Open the page from the local demo address."})
            return

        try:
            payload = self._read_json()
        except RequestError as error:
            self._json(HTTPStatus.BAD_REQUEST, {"message": str(error)})
            return

        record, cookie = self._session()
        with record.lock:
            status, result = self._act(path, payload, record.trip)
            result["state"] = _state(record.trip)
            self._json(status, result, cookie)

    def _local_host(self) -> bool:
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update(("127.0.0.1", "localhost"))
        if self.headers.get("Host") in allowed:
            return True
        self._json(HTTPStatus.FORBIDDEN, {"message": "Open the page from the local demo address."})
        return False

    def _session(self) -> tuple[WebSession, str | None]:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
        except CookieError:
            cookie = None
        return self.server.session(cookie.value if cookie else "")

    def _read_json(self) -> dict:
        if self.headers.get_content_type() != "application/json":
            raise RequestError("Send an application/json request.")
        raw_length = self.headers.get("Content-Length", "")
        if not raw_length.isascii() or not raw_length.isdecimal() or len(raw_length) > 6:
            raise RequestError("Send a valid request body.")
        length = int(raw_length)
        if not 0 < length <= MAX_BODY_BYTES:
            raise RequestError("Send a smaller request body.")
        try:
            value = json.loads(self.rfile.read(length))
        except (ValueError, RecursionError) as error:
            raise RequestError("Send a valid JSON object.") from error
        if not isinstance(value, dict):
            raise RequestError("Send a JSON object.")
        return value

    @staticmethod
    def _act(path: str, payload: dict, trip: TripSession) -> tuple[HTTPStatus, dict]:
        try:
            if path == "/api/plan":
                confirmations = payload.get("confirmations", {})
                if not isinstance(confirmations, dict) or any(not isinstance(value, str) for value in confirmations.values()):
                    raise RequestError("Choose a place from the suggested matches.")
                trip.propose_plan(_text(payload, "wishlist"), _text(payload, "must_do", ""), confirmations)
                return HTTPStatus.OK, {}
            if path == "/api/repair":
                if "confirmation_id" in payload:
                    if "message" in payload:
                        raise RequestError("Choose one repair action at a time.")
                    draft = trip.confirm_delay_only(_text(payload, "confirmation_id"))
                else:
                    draft = trip.propose_repair(_text(payload, "message"))
                if isinstance(draft, DelayConfirmation):
                    return HTTPStatus.OK, {
                        "message": f"Preview just the {draft.event.minutes}-minute delay?",
                        "delay_confirmation": {"id": draft.id, "minutes": draft.event.minutes},
                    }
                return HTTPStatus.OK, {} if draft else {"message": "The approved timetable still fits this delay."}

            proposal = trip.approve(_text(payload, "draft_id"))
            return HTTPStatus.OK, {"message": "Repair approved." if proposal.changes else "Itinerary approved."}
        except ClarificationRequired as error:
            return HTTPStatus.OK, {
                "message": str(error),
                "clarification": {
                    "entry": error.entry,
                    "candidates": [{"id": place.id, "name": place.name} for place in error.candidates],
                },
            }
        except RequestError as error:
            status = HTTPStatus.CONFLICT if isinstance(error, ApprovalError) else HTTPStatus.UNPROCESSABLE_ENTITY
            return status, {
                "message": str(error),
                "notices": [asdict(notice) for notice in error.notices],
                "violations": [asdict(violation) for violation in error.violations],
            }

    def _json(self, status: HTTPStatus, payload: dict, cookie: str | None = None) -> None:
        self._respond(status, json.dumps(payload).encode("utf-8"), "application/json", cookie)

    def _respond(self, status: HTTPStatus, body: bytes, content_type: str, cookie: str | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
        if cookie is not None:
            self.send_header("Set-Cookie", cookie)
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    options = argparse.ArgumentParser(description="Serve the local Lisbon itinerary demo.")
    options.add_argument("--port", type=int, default=8000, help="Local HTTP port (default: 8000)")
    options.add_argument("--parser", choices=("fixture", "parley"), default="fixture", help="Input parser (default: fixture)")
    args = options.parse_args()
    parser = None
    if args.parser == "parley":
        try:
            settings = ParleySettings.from_environment(FRONTEND.parent / ".env")
        except ValueError as error:
            options.error(str(error))
        parser = ParleyParser(settings)

    with DemoServer(args.port, parser=parser) as server:
        print(f"Open http://127.0.0.1:{server.server_port} in your browser.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
