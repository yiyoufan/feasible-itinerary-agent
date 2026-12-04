import json
import unittest
from dataclasses import replace
from datetime import date, timedelta
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import Mock, patch

from fia.contracts import ClosureEvent, DelayEvent, Interval, RequestError
from fia.llm.outputs import repair_event
from fia.llm.parley import ParleySettings
from fia.live.intake import TripRequest, decode_brief, interpret_trip, select_dates
from fia.live.planner import make_plan, opening_windows, repair_live, result_payload
from fia.live.research import Destination, Listing, Research, Source, guide_listings, merge_listings
from fia.web import DemoHandler, DemoServer


class LivePlanningTests(unittest.TestCase):
    def test_spring_break_without_a_range_asks_for_dates_before_calling_parley(self) -> None:
        settings = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")
        for text in ("Plan spring break in Guadalajara", "Spring break in March 2027 from March 6, budget $50"):
            with self.subTest(text=text):
                transport = Mock()
                with self.assertRaisesRegex(RequestError, "What are your break travel dates"):
                    interpret_trip(text, settings, date(2026, 12, 4), transport)
                transport.assert_not_called()

    def test_spring_break_with_explicit_dates_uses_the_window(self) -> None:
        raw = {
            "city": "Guadalajara", "origin": "Boston", "arrival_date": "2027-03-06",
            "departure_date": "2027-03-14", "activity_days": 2,
        }
        brief = decode_brief(raw, "Fly from Boston to Guadalajara for spring break, March 6–14, 2027.")
        dates = select_dates(brief, date(2026, 12, 4))
        self.assertEqual(dates.activity_days, tuple(date(2027, 3, day) for day in range(7, 14)))
        brief = decode_brief({**raw, "activity_days": 3}, "Fly from Boston to Guadalajara for spring break, March 6–14, 2027. Plan three activity days.")
        self.assertEqual(len(select_dates(brief, date(2026, 12, 4)).activity_days), 3)

    def test_live_repair_parser_grounds_reported_closure_in_the_message(self) -> None:
        reply = {"type": "closure", "place": "Guadalajara Regional Museum", "evidence": "closed temporarily"}
        self.assertEqual(
            repair_event(reply, "guadalajara regional museum closed temporarily"),
            ClosureEvent("Guadalajara Regional Museum"),
        )
        with self.assertRaisesRegex(RequestError, "Name the scheduled stop"):
            repair_event(reply, "the cathedral closed temporarily")

    def test_flexible_dates_keep_two_full_days_and_a_sunday_return(self) -> None:
        request = TripRequest("Guadalajara", origin="Boston", month="2027-02", arrival_weekdays=(3, 4), departure_weekday=6, nature_day=True)
        dates = select_dates(request, date(2026, 12, 4))
        self.assertEqual(dates.arrival, date(2027, 2, 4))
        self.assertEqual(dates.activity_days, (date(2027, 2, 5), date(2027, 2, 6)))
        self.assertEqual(dates.departure, date(2027, 2, 7))
        with self.assertRaisesRegex(RequestError, "too few full activity days"):
            select_dates(replace(request, arrival_weekdays=(4,)), date(2026, 12, 4))

    def test_brief_does_not_promote_invented_amounts_or_flight_times(self) -> None:
        raw = {"city": "Guadalajara", "hotel_nightly_usd": 50, "rental_total_usd": 90, "departure_time": "18:00"}
        request = decode_brief(raw, "Try Guadalajara with $50/night and a $80 rental cap.")
        self.assertEqual(request.hotel_nightly_usd, 50)
        self.assertIsNone(request.rental_total_usd)
        self.assertIsNone(request.departure_time)
        self.assertEqual(decode_brief(raw, "My departure is at 6 pm in Guadalajara.").departure_time, 1_080)

    def test_opening_hours_apply_to_the_requested_weekday(self) -> None:
        self.assertEqual(opening_windows("Tue-Sat 09:00-17:30; Su 10:00-16:30", date(2027, 2, 5)), (Interval(540, 1050),))
        self.assertEqual(opening_windows("Tue-Sat 09:00-17:30", date(2027, 2, 7)), ())
        self.assertIsNone(opening_windows("Hours vary on match days", date(2027, 2, 7)))

    def test_guide_and_map_evidence_merge_without_a_city_catalog(self) -> None:
        listings = guide_listings("A City", """
==See==
* {{see | name=Example museum | lat=20.68 | long=-103.35 | hours=Daily 10:00-17:00}}
==Get in==
* {{listing | type=go | name=International Airport | alt={{IATA|TST}} | lat=20.50 | long=-103.30}}
""")
        self.assertEqual(listings[1].airport_code, "TST")
        mapped = Listing("osm:node/12", "Example museum", "attraction", (20.6801, -103.35),
                         (Source("OpenStreetMap", "https://www.openstreetmap.org/node/12"),))
        combined = next(p for p in merge_listings(listings, [mapped], []) if p.name == mapped.name)
        self.assertEqual({source.label for source in combined.sources}, {"OpenStreetMap", "Wikivoyage"})

    def test_live_website_saves_and_repairs_a_draft_without_changing_return(self) -> None:
        today = date.today()
        arrive = today + timedelta(days=45)
        request = TripRequest("Example City", origin="Boston", arrival_date=arrive, activity_days=2,
                              nature_day=True, rental_car=True, airport_car_return=True)
        dates = select_dates(request, today)
        source = Source("Test provider", "https://example.invalid/source")
        city = Destination("Example City", "Example Country", 20.67, -103.38, "UTC", source)
        museum = Listing("museum", "Museum", "attraction", (20.68, -103.38), (source,), hours="Daily 09:00-18:00")
        reserve = Listing("reserve", "Nature reserve", "nature", (20.74, -103.56), (source,), outdoor=True)
        hotel = Listing("hotel", "Hotel", "hotel", city.coordinates, (source,))
        airport = Listing("airport", "Airport", "airport", (20.51, -103.3), (source,), airport_code="TST")
        research = Research(city, (museum, reserve), (hotel,), airport, (), None, None, (source,), ())
        settings = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")

        def routes(points, *, driving):
            return {origin: {other: 15 if origin != other else 0 for other in points} for origin in points}, source

        with (
            patch("fia.live.planner.route_matrix", side_effect=routes),
            patch("fia.live.planner.ParleyParser.repair_event", return_value=DelayEvent(30)) as event,
            patch.object(DemoHandler, "log_message"),
            DemoServer(0, live_settings=settings) as server,
        ):
            trip = make_plan(request, dates, research, "test-model")
            with patch("fia.web.plan_live", return_value=trip):
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    cookie, initial = self._http(server.server_port, "/api/plan", {"message": "trip"})
                    pending = initial["state"]["draft"]
                    self.assertIsNone(initial["state"]["approved"])
                    self.assertEqual([len(day["stops"]) for day in pending["trip"]["days"]], [1, 1])
                    self._http(server.server_port, "/api/approve", {"draft_id": pending["id"]}, cookie)
                    _, change = self._http(server.server_port, "/api/repair", {"day": dates.activity_days[0].isoformat(), "message": "30 minutes late"}, cookie)
                    repaired = change["state"]["draft"]["trip"]
                    self.assertEqual(repaired["transfers"], pending["trip"]["transfers"])
                    self.assertEqual(len(repaired["changes"]), 1)
                    self.assertEqual(change["state"]["approved"]["changes"], [])

                    event.return_value = ClosureEvent("museum")
                    _, wrong_day = self._http(server.server_port, "/api/repair", {
                        "day": dates.activity_days[1].isoformat(), "message": "museum closed temporarily",
                    }, cookie, expected_status=422)
                    self.assertIn(dates.activity_days[0].isoformat(), wrong_day["message"])
                    _, closure = self._http(server.server_port, "/api/repair", {
                        "day": dates.activity_days[0].isoformat(), "message": "museum closed temporarily",
                    }, cookie)
                    closed = closure["state"]["draft"]["trip"]
                    self.assertEqual(closed["days"][0]["stops"], [])
                    self.assertEqual(closed["days"][1], pending["trip"]["days"][1])
                    self.assertEqual(closed["transfers"], pending["trip"]["transfers"])
                    self.assertEqual(closed["changes"][0]["after"], "Removed · reported closed")
                    self.assertEqual(len(closure["state"]["approved"]["days"][0]["stops"]), 1)
                finally:
                    server.shutdown()
                    worker.join(5)

    def _http(self, port, path, body, cookie="", expected_status=200):
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", path, json.dumps(body), {"Content-Type": "application/json", "Cookie": cookie})
            response = connection.getresponse()
            payload = json.load(response)
            self.assertEqual(response.status, expected_status, payload)
            return (response.getheader("Set-Cookie") or cookie).split(";", 1)[0], payload
        finally:
            connection.close()
