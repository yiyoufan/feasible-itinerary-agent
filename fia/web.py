import argparse
import json
import os
import time
from collections import deque
from copy import copy
from dataclasses import asdict, dataclass
from datetime import date
from http import HTTPStatus
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from secrets import token_urlsafe
from threading import BoundedSemaphore, Lock, Thread

from fia.actions import ApprovalError, DelayConfirmation, TripSession
from fia.contracts import ClarificationRequired, RequestError, VerifiedPlan, clock_time
from fia.data import TripData, load_lisbon
from fia.llm import TextParser
from fia.llm.outputs import ChangeReview, change_review
from fia.llm.parley import ParleyParser, ParleySettings
from fia.live.intake import TripClarification, decode_brief, trip_completion
from fia.live.planner import LiveTrip, compare_trips, plan_live, rental_change_facts, repair_live, result_payload
from fia.live.progress import GenerationCancelled, checkpoint, generation_progress
from fia.live.revisions import apply_revision, read_revision
from fia.pipeline import ItineraryPipeline


FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/live.css": ("live.css", "text/css; charset=utf-8"),
    "/live.js": ("live.js", "text/javascript; charset=utf-8"),
}
SESSION_COOKIE = "fia_session"
MAX_BODY_BYTES = 24_576
POST_PATHS = {"/api/plan", "/api/repair", "/api/revise", "/api/approve"}
MODEL_PATHS = {"/api/plan", "/api/repair", "/api/revise"}  # actions that call Parley; usage limits apply
PROGRESS_STAGES = ("read", "research", "schedule", "verify")
_LIVE_RESULT_FIELDS = ("approved_live", "approved_id", "draft_live", "previous_live", "pending_messages", "follow_up", "previous_result_only")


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


@dataclass(frozen=True)
class LiveDraft:
    id: str
    trip: LiveTrip
    baseline: LiveTrip | None
    kind: str = "plan"  # "plan", "repair" or "revision"


@dataclass
class GenerationJob:
    id: str
    action: str
    stage: str = "read"
    status: str = "running"
    response: dict | None = None
    ok: bool = False

    def snapshot(self) -> dict:
        return {"id": self.id, "action": self.action, "stage": self.stage, "status": self.status,
                "response": self.response, "ok": self.ok}


class WebSession:
    def __init__(self, pipeline: ItineraryPipeline | None) -> None:
        self.trip = TripSession(pipeline) if pipeline is not None else None
        self.approved_live: LiveTrip | None = None
        self.approved_id: str | None = None  # id of the draft that became the saved itinerary
        self.draft_live: LiveDraft | None = None
        self.previous_live: LiveTrip | None = None
        self.pending_messages: tuple[str, ...] = ()
        self.follow_up: dict[str, str] | None = None
        self.previous_result_only = False
        self.generation: GenerationJob | None = None
        self.lock = Lock()

    def version_id(self) -> str | None:
        """The itinerary version on screen: the draft if there is one, else the saved trip."""
        return self.draft_live.id if self.draft_live else self.approved_id

    def state(self) -> dict:
        if self.trip is not None:
            return _state(self.trip)
        draft = self.draft_live
        return {
            "parser_mode": "live",
            "approved": result_payload(self.approved_live) if self.approved_live else None,
            "draft": {"id": draft.id, "kind": draft.kind, "trip": result_payload(draft.trip)} if draft else None,
            "version_id": self.version_id(),
            "follow_up": self.follow_up,
            "previous_result_only": self.previous_result_only,
            "rental_changes": rental_change_facts(draft.baseline, draft.trip)
            if draft and draft.baseline and draft.kind in {"repair", "revision"} else [],
            "can_compare": bool(draft.baseline if draft else self.previous_live),
        }

    def comparison(self) -> dict:
        draft = self.draft_live
        before, after = (draft.baseline, draft.trip) if draft else (self.previous_live, self.approved_live)
        return {
            "preview": draft is not None,
            "has_baseline": before is not None,
            "facts": compare_trips(before, after),
        }


def _review_response(review: ChangeReview, comparison: dict) -> dict:
    facts = comparison["facts"]
    if not comparison["has_baseline"]:
        message = "There isn't an earlier itinerary in this session to compare."
    elif not facts:
        message = "Both versions have the same scheduled visits, travel dates, base, and budget caps."
    else:
        message = "Changes in the preview" if comparison["preview"] else "Changes since the previous saved itinerary"
    order = dict.fromkeys((*review.highlights, *range(1, len(facts) + 1)))
    return {"message": message, "change_facts": [facts[index - 1] for index in order if 1 <= index <= len(facts)]}


class UsageLimiter:
    """Caps model-backed requests so a public site can't drain the Parley credits.

    per_client_hour: requests per visitor (IP address) in any rolling hour.
    per_day: requests for the whole site in any rolling 24 hours. This is the hard cap:
    a visitor can dodge the per-IP limit by changing networks, but not this one.
    0 turns a limit off (the default for local runs).
    """

    def __init__(self, per_client_hour: int = 0, per_day: int = 0, clock=time.monotonic) -> None:
        self.per_client_hour = per_client_hour
        self.per_day = per_day
        self.clock = clock
        self.lock = Lock()
        self.clients: dict[str, deque[float]] = {}
        self.site: deque[float] = deque()

    def allow(self, client: str) -> str | None:
        """Count the request and return None, or return a message saying why it was refused."""
        if not (self.per_client_hour or self.per_day):
            return None
        now = self.clock()
        with self.lock:
            while self.site and now - self.site[0] >= 86_400:
                self.site.popleft()
            hits = self.clients.setdefault(client, deque())
            while hits and now - hits[0] >= 3_600:
                hits.popleft()
            if self.per_day and len(self.site) >= self.per_day:
                return "This demo has reached today's usage limit. Please try again tomorrow."
            if self.per_client_hour and len(hits) >= self.per_client_hour:
                return "You've reached this demo's hourly limit. Please try again later."
            hits.append(now)
            self.site.append(now)
            if len(self.clients) > 10_000:
                self.clients = {k: v for k, v in self.clients.items() if v and now - v[-1] < 3_600}
            return None


class DemoServer(ThreadingHTTPServer):
    def __init__(self, port: int, data: TripData | None = None, *, parser: TextParser | None = None,
                 live_settings: ParleySettings | None = None, host: str = "127.0.0.1",
                 public_hosts: tuple[str, ...] = (), limiter: UsageLimiter | None = None) -> None:
        self.pipeline = None if live_settings else ItineraryPipeline(data if data is not None else load_lisbon(), parser=parser)
        self.live_settings = live_settings
        self.research_slots = BoundedSemaphore(2)
        self.generation_slots = BoundedSemaphore(4)
        self.sessions: dict[str, WebSession] = {}
        self.sessions_lock = Lock()
        # Hostnames a public deployment answers to, e.g. "myapp.onrender.com". Empty = local only.
        # Behind such a host, a proxy terminates HTTPS and sets X-Forwarded-* headers.
        self.public_hosts = frozenset(h.strip().lower() for h in public_hosts if h.strip())
        self.limiter = limiter or UsageLimiter()
        super().__init__((host, port), DemoHandler)

    def session(self, session_id: str, secure: bool = False) -> tuple[WebSession, str | None]:
        with self.sessions_lock:
            existing = self.sessions.get(session_id)
            if existing is not None:
                return existing, None
            new_id = token_urlsafe(24)
            record = WebSession(self.pipeline)
            self.sessions[new_id] = record
            cookie = f"{SESSION_COOKIE}={new_id}; Path=/; HttpOnly; SameSite=Strict"
            return record, cookie + "; Secure" if secure else cookie


class DemoHandler(BaseHTTPRequestHandler):
    server: DemoServer

    def do_GET(self) -> None:
        path = self.path.partition("?")[0]
        if path == "/healthz":  # for the host's health checks, which may not send our hostname
            self._respond(HTTPStatus.OK, b"ok", "text/plain; charset=utf-8")
            return
        if not self._allowed_host():
            return
        if path in STATIC_FILES:
            name, content_type = STATIC_FILES[path]
            if path == "/" and self.server.live_settings is not None:
                name = "live.html"
            self._respond(HTTPStatus.OK, (FRONTEND / name).read_bytes(), content_type)
        elif path == "/api/session":
            record, cookie = self._session()
            with record.lock:
                payload = {"state": record.state()}
                if record.generation and record.generation.status == "running":
                    payload["job"] = record.generation.snapshot()
            self._json(HTTPStatus.OK, payload, cookie)
        elif path == "/api/generation" and self.server.live_settings is not None:
            record, cookie = self._session()
            with record.lock:
                payload = self._generation_payload(record)
            self._json(HTTPStatus.OK, payload, cookie)
        else:
            self._json(HTTPStatus.NOT_FOUND, {"message": "Page not found."})

    def do_POST(self) -> None:
        if not self._allowed_host():
            return
        path = self.path.partition("?")[0]
        live_paths = {"/api/resume", "/api/generation", "/api/generation/cancel"}
        if path not in POST_PATHS and not (self.server.live_settings is not None and path in live_paths):
            self._json(HTTPStatus.NOT_FOUND, {"message": "Action not found."})
            return
        origin = self.headers.get("Origin")
        host = self.headers["Host"]
        scheme = "https" if self._is_public() else "http"
        if origin and origin != f"{scheme}://{host}":
            self._json(HTTPStatus.FORBIDDEN, {"message": "Open the page from the site's own address."})
            return

        try:
            payload = self._read_json()
        except RequestError as error:
            self._json(HTTPStatus.BAD_REQUEST, {"message": str(error)})
            return

        if path in MODEL_PATHS:
            refusal = self.server.limiter.allow(self._client_id())
            if refusal is not None:
                self._json(HTTPStatus.TOO_MANY_REQUESTS, {"message": refusal})
                return

        record, cookie = self._session()
        with record.lock:
            if path == "/api/generation":
                status, result = self._start_generation(record, payload)
            elif path == "/api/generation/cancel":
                status, result = self._cancel_generation(record, payload)
            elif record.generation and record.generation.status == "running":
                status, result = HTTPStatus.CONFLICT, {"message": "Wait for the current request or cancel it first."}
            elif record.trip is not None:
                status, result = self._act(path, payload, record.trip)
            else:
                status, result = self._act_live(path, payload, record)
            if path not in {"/api/generation", "/api/generation/cancel"}:
                result["state"] = record.state()
        self._json(status, result, cookie)

    @staticmethod
    def _generation_payload(session: WebSession) -> dict:
        job = session.generation
        result = {"job": job.snapshot() if job else None}
        if job is None or job.status != "running":
            result["state"] = session.state()
        return result

    def _start_generation(self, session: WebSession, payload: dict) -> tuple[HTTPStatus, dict]:
        action, inputs = payload.get("action"), payload.get("input")
        if not isinstance(action, str) or action not in MODEL_PATHS or not isinstance(inputs, dict):
            return HTTPStatus.BAD_REQUEST, {"message": "Choose a planning or revision request."}
        if session.generation and session.generation.status == "running":
            return HTTPStatus.CONFLICT, self._generation_payload(session)
        if not self.server.generation_slots.acquire(blocking=False):
            return HTTPStatus.SERVICE_UNAVAILABLE, {"message": "Live research is busy. Try again shortly."}
        refusal = self.server.limiter.allow(self._client_id())
        if refusal is not None:
            self.server.generation_slots.release()
            return HTTPStatus.TOO_MANY_REQUESTS, {"message": refusal}
        job = GenerationJob(token_urlsafe(18), action)
        staged = copy(session)
        session.generation = job
        try:
            Thread(target=self._run_generation, args=(session, staged, job, inputs), daemon=True).start()
        except RuntimeError:
            self.server.generation_slots.release()
            session.generation = None
            return HTTPStatus.SERVICE_UNAVAILABLE, {"message": "Could not start this request. Try again."}
        return HTTPStatus.ACCEPTED, self._generation_payload(session)

    def _run_generation(self, session: WebSession, staged: WebSession, job: GenerationJob, payload: dict) -> None:
        def publish(stage: str | None) -> None:
            with session.lock:
                if job.status != "running":
                    raise GenerationCancelled()
                if stage and PROGRESS_STAGES.index(stage) > PROGRESS_STAGES.index(job.stage):
                    job.stage = stage

        token = generation_progress.set(publish)
        try:
            checkpoint()
            status, response = self._act_live(job.action, payload, staged)
            with session.lock:
                if job.status == "running":
                    for key in _LIVE_RESULT_FIELDS:
                        setattr(session, key, getattr(staged, key))
                    job.ok = status < 400
                    job.response = response
                    job.status = "finished"
        except GenerationCancelled:
            pass
        except Exception as error:
            self.log_error("Generation failed (%s)", type(error).__name__)
            with session.lock:
                if job.status == "running":
                    job.response = {"message": "The server could not complete this request. Try again."}
                    job.status = "finished"
        finally:
            generation_progress.reset(token)
            self.server.generation_slots.release()

    def _cancel_generation(self, session: WebSession, payload: dict) -> tuple[HTTPStatus, dict]:
        job = session.generation
        if job is None or job.id != payload.get("id"):
            return HTTPStatus.CONFLICT, self._generation_payload(session)
        if job.status == "running":
            job.status = "cancelled"
        return HTTPStatus.OK, self._generation_payload(session)

    def _allowed_host(self) -> bool:
        """Answer only to our own names: localhost, or the configured public hostnames.
        This blocks DNS-rebinding tricks against a local server."""
        port = self.server.server_port
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if port == 80:
            allowed.update(("127.0.0.1", "localhost"))
        if self.headers.get("Host") in allowed or self._is_public():
            return True
        self._json(HTTPStatus.FORBIDDEN, {"message": "Open the page from the site's own address."})
        return False

    def _is_public(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        name, _, port = host.partition(":")
        return name in self.server.public_hosts and port in ("", "443")

    def _client_id(self) -> str:
        """Visitor address for the per-visitor limit. Behind the host's proxy the real address
        is in X-Forwarded-For; it's only trusted for requests that came through a public hostname."""
        if self._is_public():
            forwarded = self.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            if forwarded:
                return forwarded
        return self.client_address[0]

    def _session(self) -> tuple[WebSession, str | None]:
        try:
            cookie = SimpleCookie(self.headers.get("Cookie", "")).get(SESSION_COOKIE)
        except CookieError:
            cookie = None
        secure = self._is_public() and self.headers.get("X-Forwarded-Proto", "").split(",")[0].strip() == "https"
        return self.server.session(cookie.value if cookie else "", secure)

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
            if path == "/api/revise":
                raise RequestError("Revisions are available in the live planner (python -m fia.web --live).")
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

    def _act_live(self, path: str, payload: dict, session: WebSession) -> tuple[HTTPStatus, dict]:
        try:
            settings = self.server.live_settings
            if path == "/api/resume":
                if not session.previous_result_only or _text(payload, "version_id") != session.version_id():
                    raise ApprovalError("This previous result is no longer available. Refresh the itinerary and try again.")
                session.previous_result_only = False
                session.pending_messages = ()
                session.follow_up = None
                return HTTPStatus.OK, {"message": "You are back to the previous itinerary."}
            if session.previous_result_only and path != "/api/plan":
                raise ApprovalError("Return to the previous itinerary before changing or saving it.")
            if path == "/api/plan":
                message = _text(payload, "message").strip()
                earlier = () if payload.get("new_trip") is True else session.pending_messages
                today = date.today()
                comparison = session.comparison()
                reply = trip_completion(
                    message, settings, today, earlier_messages=earlier,
                    clarification_field=session.follow_up["field"] if earlier and session.follow_up else None,
                    comparison=comparison,
                )
                review = change_review(reply, message)
                if review is not None:
                    return HTTPStatus.OK, _review_response(review, comparison)

                session.previous_result_only = session.version_id() is not None
                try:
                    request = decode_brief(reply, "\n".join((*earlier, message)), today)
                except TripClarification as question:
                    return self._ask_trip_question(session, question, earlier, message)
                if not self.server.research_slots.acquire(blocking=False):
                    return HTTPStatus.SERVICE_UNAVAILABLE, {"message": "Live research is busy. Try again shortly."}
                try:
                    trip = plan_live(request, settings, today)
                except TripClarification as question:
                    return self._ask_trip_question(session, question, earlier, message)
                finally:
                    self.server.research_slots.release()
                baseline = session.approved_live or (session.draft_live.trip if session.draft_live else None)
                session.draft_live = LiveDraft(token_urlsafe(18), trip, baseline, "plan")
                session.pending_messages = ()
                session.follow_up = None
                session.previous_result_only = False
                return HTTPStatus.OK, {}
            if path == "/api/repair":
                selected_day = payload.get("day")
                try:
                    day = date.fromisoformat(selected_day) if isinstance(selected_day, str) else None
                except ValueError:
                    day = None
                comparison = session.comparison()
                trip = repair_live(session.approved_live, day, _text(payload, "message"), settings, comparison=comparison)
                if isinstance(trip, ChangeReview):
                    return HTTPStatus.OK, _review_response(trip, comparison)
                if not trip.changes:
                    return HTTPStatus.OK, {"message": "The current schedule still fits this delay."}
                session.draft_live = LiveDraft(token_urlsafe(18), trip, session.approved_live, "repair")
                return HTTPStatus.OK, {}
            if path == "/api/revise":
                return self._revise_live(payload, session, settings)
            draft = session.draft_live
            if draft is None or draft.id != _text(payload, "draft_id"):
                raise ApprovalError("This draft is no longer available. Create a new preview.")
            session.previous_live = session.approved_live or draft.baseline
            session.approved_live = draft.trip
            session.approved_id = draft.id
            session.draft_live = None
            return HTTPStatus.OK, {"message": "Trip saved in this session."}
        except RequestError as error:
            if path == "/api/plan" and session.version_id() is not None:
                session.previous_result_only = True
            status = HTTPStatus.CONFLICT if isinstance(error, ApprovalError) else HTTPStatus.UNPROCESSABLE_ENTITY
            return status, {"message": str(error), "violations": [asdict(v) for v in error.violations]}

    def _revise_live(self, payload: dict, session: WebSession, settings: ParleySettings) -> tuple[HTTPStatus, dict]:
        """Preview a revision of the itinerary on screen. The saved trip changes only on approval."""
        message = _text(payload, "message")
        current = session.draft_live
        trip = current.trip if current else session.approved_live
        requested = payload.get("version_id")
        if trip is not None and requested is not None and requested != session.version_id():
            raise ApprovalError("This itinerary changed since you opened it. Review the latest version and try again.")
        selected = payload.get("date")
        selected = selected if isinstance(selected, str) and selected else None
        if selected is not None:
            try:
                date.fromisoformat(selected)
            except ValueError as error:
                raise RequestError("Choose a day from the list.") from error
        comparison = session.comparison()
        revision = read_revision(trip, message, settings, selected, comparison)
        if isinstance(revision, ChangeReview):
            return HTTPStatus.OK, _review_response(revision, comparison)
        if not self.server.research_slots.acquire(blocking=False):
            return HTTPStatus.SERVICE_UNAVAILABLE, {"message": "Live research is busy. Try again shortly."}
        try:
            revised = apply_revision(trip, revision, settings, date.today())
        finally:
            self.server.research_slots.release()
        session.draft_live = LiveDraft(token_urlsafe(18), revised, trip, "revision")
        return HTTPStatus.OK, {}

    @staticmethod
    def _ask_trip_question(
        session: WebSession, question: TripClarification, earlier: tuple[str, ...], message: str,
    ) -> tuple[HTTPStatus, dict]:
        messages = (*earlier, message)
        session.pending_messages = (messages[0], *messages[1:][-2:])
        session.follow_up = {"field": question.field, "message": str(question)}
        return HTTPStatus.OK, {"message": str(question), "question": question.field}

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


def _env_int(name: str, default: int) -> int:
    value = os.environ.get(name, "").strip()
    return int(value) if value.isdecimal() else default


def main() -> None:
    on_render = bool(os.environ.get("RENDER"))
    options = argparse.ArgumentParser(description="Serve the itinerary demo (locally, or as a public site).")
    options.add_argument("--host", default=os.environ.get("HOST") or ("0.0.0.0" if on_render else "127.0.0.1"),
                         help="Address to listen on (default: 127.0.0.1; 0.0.0.0 on Render)")
    options.add_argument("--port", type=int, default=_env_int("PORT", 8000), help="HTTP port (default: $PORT or 8000)")
    options.add_argument("--public-host", action="append", default=[],
                         help="Public hostname to answer to, e.g. myapp.onrender.com (repeatable). "
                              "RENDER_EXTERNAL_HOSTNAME and FIA_PUBLIC_HOSTS (comma-separated) are added automatically.")
    options.add_argument("--parser", choices=("fixture", "parley"), default="fixture", help="Input parser (default: fixture)")
    options.add_argument("--live", action="store_true", help="Run the live online research planner with Parley")
    args = options.parse_args()
    public_hosts = [*args.public_host, *os.environ.get("FIA_PUBLIC_HOSTS", "").split(","),
                    os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")]
    public_hosts = [h.strip() for h in public_hosts if h.strip()]
    # Public sites get usage limits by default so strangers can't drain the Parley credits.
    limiter = UsageLimiter(_env_int("FIA_LIMIT_PER_HOUR", 20 if public_hosts else 0),
                           _env_int("FIA_LIMIT_PER_DAY", 200 if public_hosts else 0))
    parser = None
    settings = None
    if args.parser == "parley" or args.live:
        try:
            settings = ParleySettings.from_environment(FRONTEND.parent / ".env")
        except ValueError as error:
            options.error(str(error))
        if not args.live:
            parser = ParleyParser(settings)

    with DemoServer(args.port, parser=parser, live_settings=settings if args.live else None, host=args.host,
                    public_hosts=tuple(public_hosts), limiter=limiter) as server:
        if public_hosts:
            print(f"Serving https://{public_hosts[0]} (listening on {args.host}:{server.server_port}); "
                  f"limits: {limiter.per_client_hour}/hour per visitor, {limiter.per_day}/day in total.", flush=True)
        else:
            print(f"Open http://127.0.0.1:{server.server_port} in your browser.", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
