import json
import unittest
from dataclasses import replace
from datetime import date, timedelta
from http.client import HTTPConnection
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlsplit

from fia.contracts import ClosureEvent, Interval, RequestError
from fia.llm.outputs import repair_event
from fia.llm.parley import ParleySettings
from fia.live.intake import TripRequest, decode_brief, interpret_trip, select_dates
from fia.live.planner import make_plan, opening_windows, repair_live, result_payload
from fia.live.progress import checkpoint
from fia.live.research import Destination, Listing, Research, Source, guide_listings, merge_listings
from fia.web import DemoHandler, DemoServer, WebSession


class LivePlanningTests(unittest.TestCase):
    def test_generation_progress_cancel_keeps_draft_and_allows_retry(self) -> None:
        today = date.today()
        source = Source("Test provider", "https://example.test/guide")
        settings = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")

        def trip(city):
            request = TripRequest(city, activity_days=1)
            research = Research(Destination(city, "Test Country", 20.67, -103.35, "UTC", source),
                                (), (), None, (), None, None, (source,), ())
            return make_plan(request, select_dates(request, today), research, "test")

        prior, replacement = trip("Guadalajara"), trip("Boston")
        researching, release, worker_stopped = Event(), Event(), Event()
        attempts = 0

        def plan(*args):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return prior
            checkpoint("research")
            if attempts == 2:
                researching.set()
                try:
                    self.assertTrue(release.wait(5))
                    checkpoint("schedule")
                finally:
                    worker_stopped.set()
            checkpoint("verify")
            return replacement

        with (patch("fia.web.plan_live", side_effect=plan), patch("fia.web.trip_completion", return_value={"city": "Guadalajara"}),
              patch.object(DemoHandler, "log_message"), DemoServer(0, live_settings=settings) as server):
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            port = server.server_port

            def read(path):
                connection = HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request("GET", path, headers={"Cookie": cookie})
                    return json.load(connection.getresponse())
                finally:
                    connection.close()

            try:
                cookie, original = self._http(port, "/api/plan", {"message": "Plan Guadalajara"})
                draft_id = original["state"]["draft"]["id"]
                action = {"action": "/api/plan", "input": {"message": "Plan a different trip"}}
                _, started = self._http(port, "/api/generation", action, cookie, expected_status=202)
                job_id = started["job"]["id"]
                self.assertTrue(researching.wait(5))
                active = read("/api/session")
                self.assertEqual(active["job"]["stage"], "research")
                self.assertEqual(active["state"]["draft"]["id"], draft_id)
                self._http(port, "/api/approve", {"draft_id": draft_id}, cookie, expected_status=409)
                _, cancelled = self._http(port, "/api/generation/cancel", {"id": job_id}, cookie)
                self.assertEqual(cancelled["job"]["status"], "cancelled")
                self.assertEqual(cancelled["state"], original["state"])
                release.set()
                self.assertTrue(worker_stopped.wait(5))
                self.assertEqual(read("/api/generation")["job"]["status"], "cancelled")
                self._http(port, "/api/generation", action, cookie, expected_status=202)
                deadline = monotonic() + 5
                while (finished := read("/api/generation"))["job"]["status"] == "running" and monotonic() < deadline:
                    sleep(.01)
                self.assertTrue(finished["job"]["ok"], finished)
                self.assertEqual(finished["state"]["draft"]["trip"]["destination"], "Boston")
                self.assertEqual(finished["job"]["stage"], "verify")
            finally:
                release.set()
                server.shutdown()
                worker.join(5)

    def test_daily_lunch_and_four_free_days_appear_without_overlapping_visits_or_travel(self) -> None:
        today = date(2026, 12, 4)
        arrive = today + timedelta(days=7)
        depart = arrive + timedelta(days=6)
        request = TripRequest("Guadalajara", origin="Boston", arrival_date=arrive, departure_date=depart, activity_days=1)
        source = Source("Test provider", "https://example.test/guide")
        city = Destination("Guadalajara", "Mexico", 20.67, -103.35, "UTC", source)
        places = tuple(Listing(str(i), f"Landmark {i}", "attraction", (20.67 + i * .001, -103.35), (source,))
                       for i in range(1, 7))
        research = Research(city, places, (), None, (), None, None, (source,), ())

        def routes(points, *, driving):
            return {a: {b: 0 if a == b else 2 for b in points} for a in points}, source

        with patch("fia.live.planner.route_matrix", side_effect=routes):
            trip = result_payload(make_plan(request, select_dates(request, today), research, "test"))
        day = trip["days"][0]
        lunch = next(block for block in day["free_time"] if block["label"] == "Lunch break")
        self.assertEqual((lunch["start"], lunch["end"]), ("12:30", "13:30"))
        self.assertNotIn("restaurant", lunch)
        self.assertIn("lunch+restaurants+near", lunch["search"])
        self.assertTrue(any(block["start"] >= lunch["end"] for block in day["stops"]))
        self.assertTrue(all(block["end"] <= lunch["start"] or block["start"] >= lunch["end"]
                            for block in (*day["stops"], *day["legs"])))
        self.assertEqual([item["day"] for item in trip["open_days"] if item["label"] == "Free day"],
                         [(arrive + timedelta(days=offset)).isoformat() for offset in range(2, 6)])

    def test_lunch_suggests_only_a_nearby_restaurant_open_for_a_full_meal(self) -> None:
        today = date(2026, 12, 4)
        source = Source("Test provider", "https://example.test/guide")
        city = Destination("Guadalajara", "Mexico", 20.67, -103.35, "UTC", source)
        restaurant = Listing("open", "Nearby kitchen", "dining", (20.671, -103.35), (source,),
                             mapped_hours="Sa 12:40-15:00", cuisine="Mexican")
        dining = (replace(restaurant, id="closed", coordinates=city.coordinates, mapped_hours="Sa 13:00-13:15"),
                  replace(restaurant, id="unknown", coordinates=city.coordinates, mapped_hours=None),
                  replace(restaurant, id="far", coordinates=(20.69, -103.35)), restaurant)
        research = Research(city, (), (), None, (), None, None, (source,), (), dining)
        request = TripRequest("Guadalajara", activity_days=1)
        trip = result_payload(make_plan(request, select_dates(request, today), research, "test"))
        lunch = next(block for block in trip["days"][0]["free_time"] if block["kind"] == "lunch")
        choice = lunch["restaurant"]
        self.assertEqual(choice["name"], "Nearby kitchen")
        self.assertEqual((choice["meal_start"], choice["meal_end"]), ("12:40", "13:20"))
        self.assertEqual(choice["walk_minutes"], 3)
        self.assertEqual(choice["sources"][0]["url"], source.url)
        self.assertEqual(parse_qs(urlsplit(choice["directions"]).query)["travelmode"], ["walking"])

    def test_named_restaurant_and_hotel_search_occupancy_in_trip_result(self) -> None:
        today = date(2026, 12, 4)
        text = "Guadalajara for one activity day, four adults and two rooms. Include dinner at Lunar Garden 2099."
        request = decode_brief({"city": "Guadalajara", "must_do": ["Lunar Garden 2099"]}, text, today)
        source = Source("Test provider", "https://example.test/guide")
        city = Destination("Guadalajara", "Mexico", 20.67, -103.35, "UTC", source)
        hotel = Listing("hotel", "Central Hotel", "hotel", city.coordinates, (source,))
        research = Research(city, (), (hotel,), None, (), None, None, (source,), ())
        result = result_payload(make_plan(request, select_dates(request, today), research, "test"))
        params = parse_qs(urlsplit(result["hotels"][0]["rates"]).query)
        self.assertEqual(result["hotel_occupancy"], {"adults": 4, "rooms": 2})
        self.assertEqual((params["group_adults"], params["no_rooms"]), (["4"], ["2"]))
        self.assertEqual(result["unplanned_requested_stops"], [
            {"name": "Lunar Garden 2099", "reason": "Could not verify this place in the available sources."},
        ])

    def test_boston_library_to_finish_line_links_to_the_single_walking_leg(self) -> None:
        today = date(2026, 12, 4)
        source = Source("OSRM matrix", "https://example.test/table/v1/driving/full-day")
        city = Destination("Boston", "United States", 42.34935, -71.07835, "UTC", source)
        library = Listing("library", "Boston Public Library", "attraction", (42.34933, -71.07816), (source,))
        finish = Listing("finish", "Marathon Finish Line", "attraction", (42.34979, -71.07848), (source,))
        request = TripRequest("Boston", activity_days=1, must_do=(library.name, finish.name))
        research = Research(city, (library, finish), (), None, (), None, None, (source,), ())

        def routes(points, *, driving):
            return {a: {b: 0 if a == b else 1 if a == "base" and b == "library" else 3 for b in points}
                    for a in points}, source

        with patch("fia.live.planner.route_matrix", side_effect=routes):
            day = result_payload(make_plan(request, select_dates(request, today), research, "test"))["days"][0]
        leg = next(leg for leg in day["legs"] if (leg["from"], leg["to"]) == (library.name, finish.name))
        self.assertEqual(leg["route"]["label"], "Walking directions")
        url = urlsplit(leg["route"]["url"])
        self.assertEqual((url.netloc, url.path), ("www.google.com", "/maps/dir/"))
        self.assertEqual(parse_qs(url.query), {
            "api": ["1"], "origin": ["42.34933,-71.07816"], "destination": ["42.34979,-71.07848"], "travelmode": ["walking"],
        })
        self.assertEqual(day["routing_source"]["url"], source.url)

    def test_rejected_boston_request_disables_previous_guadalajara_save_until_resumed(self) -> None:
        today = date.today()
        source = Source("Test provider", "https://example.test/guide")
        research = Research(Destination("Guadalajara", "Mexico", 20.67, -103.35, "UTC", source),
                            (), (), None, (), None, None, (source,), ())
        request = TripRequest("Guadalajara", activity_days=1)
        trip = make_plan(request, select_dates(request, today), research, "test")
        session = WebSession(None)
        handler = Mock()
        handler.server.research_slots.acquire.return_value = True

        def act(path, payload):
            return DemoHandler._act_live(handler, path, payload, session)[0]

        with (patch("fia.web.trip_completion", side_effect=[{"city": "Guadalajara"}, {"city": "Boston", "trip_days": 15}]),
              patch("fia.web.plan_live", return_value=trip)):
            self.assertEqual(act("/api/plan", {"message": "Guadalajara for one activity day"}), 200)
            draft_id = session.version_id()
            self.assertEqual(act("/api/plan", {"message": "A mandatory 15-day trip to Boston"}), 422)
        self.assertTrue(session.state()["previous_result_only"])
        self.assertEqual(session.state()["draft"]["trip"]["destination"], "Guadalajara")
        self.assertEqual(act("/api/approve", {"draft_id": draft_id}), 409)
        self.assertEqual(act("/api/resume", {"version_id": draft_id}), 200)
        self.assertEqual(act("/api/approve", {"draft_id": draft_id}), 200)

    def test_spring_break_without_a_range_calls_parley_and_proposes_a_week(self) -> None:
        settings = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")
        transport = Mock(return_value={"city": "Guadalajara", "origin": "Boston"})
        today = date(2026, 12, 4)
        text = "Plan spring break in Guadalajara from Boston."
        brief = interpret_trip(text, settings, today, transport)
        transport.assert_called_once()
        dates = select_dates(brief, today)
        self.assertEqual(dates.arrival.month, 3)
        self.assertEqual((dates.departure - dates.arrival).days + 1, 7)
        self.assertEqual(len(dates.activity_days), 5)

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

    def test_trip_length_and_activity_length_are_distinct(self) -> None:
        raw = {"city": "Bogotá", "origin": "Bogota", "arrival_date": "2027-03-10", "activity_days": 2}
        today = date(2026, 12, 4)
        brief = decode_brief(raw, "a march 10 days trip to Bogota", today)
        self.assertEqual((brief.month, brief.trip_days), ("2027-03", 10))
        self.assertIsNone(brief.arrival_date)
        self.assertIsNone(brief.origin)
        brief = decode_brief({**raw, "origin": "Boston"}, "a march 10 days trip to Bogota\nBoston", today)
        dates = select_dates(brief, today)
        self.assertEqual((dates.arrival, dates.departure), (date(2027, 3, 1), date(2027, 3, 10)))
        self.assertEqual(len(dates.activity_days), 8)
        local = decode_brief({**raw, "local_only_evidence": "local itinerary only"},
                             "a March 10-day trip to Bogota, local itinerary only", today)
        self.assertTrue(local.local_only)
        self.assertEqual(len(select_dates(local, today).activity_days), 10)
        full_days = decode_brief({**raw, "origin": "Boston", "arrival_date": None},
                                 "March ten full activity days in Bogota from Boston", today)
        self.assertEqual(len(select_dates(full_days, today).activity_days), 10)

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

        def model_reply(settings, instructions, user_data):
            prompt = json.loads(user_data)
            if prompt["text"] == "Example City from Boston":
                return {"city": "Example City", "origin": "Boston"}
            if prompt["text"] == "What changed?":
                return {"type": "review_changes", "highlights": [999, 1, 1]}
            if prompt["text"] == "30 minutes late":
                return {"type": "delay", "minutes": 30, "evidence": "30 minutes"}
            return {"type": "closure", "place": "the museum", "evidence": "closed temporarily"}

        with (
            patch("fia.live.planner.route_matrix", side_effect=routes),
            patch("fia.llm.parley.chat_completion", side_effect=model_reply) as repair_model,
            patch("fia.live.intake.chat_completion", side_effect=model_reply) as trip_model,
            patch.object(DemoHandler, "log_message"),
            DemoServer(0, live_settings=settings) as server,
        ):
            trip = make_plan(request, dates, research, "test-model")
            with patch("fia.web.plan_live", return_value=trip):
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    cookie, initial = self._http(server.server_port, "/api/plan", {"message": "Example City from Boston"})
                    trip_model.assert_called_once()
                    pending = initial["state"]["draft"]
                    self.assertIsNone(initial["state"]["approved"])
                    self.assertEqual([len(day["stops"]) for day in pending["trip"]["days"]], [1, 1])
                    self._http(server.server_port, "/api/approve", {"draft_id": pending["id"]}, cookie)
                    _, change = self._http(server.server_port, "/api/repair", {"day": dates.activity_days[0].isoformat(), "message": "30 minutes late"}, cookie)
                    repaired = change["state"]["draft"]["trip"]
                    self.assertEqual(repaired["transfers"], pending["trip"]["transfers"])
                    self.assertEqual(len(repaired["changes"]), 1)
                    self.assertEqual(change["state"]["approved"]["changes"], [])
                    self.assertEqual(repair_model.call_count, 1)
                    repair_context = json.loads(repair_model.call_args.args[2])["itinerary"]
                    self.assertEqual(repair_context["stops"][0]["name"], "Museum")
                    self.assertEqual(repair_context["return_transfer"][0]["terminal"], repaired["transfers"][0]["terminal"])

                    _, review = self._http(server.server_port, "/api/repair", {"message": "What changed?"}, cookie)
                    self.assertEqual(repair_model.call_count, 2)
                    self.assertEqual(len(review["change_facts"]), 1)
                    self.assertIn("Moved Museum", review["change_facts"][0])
                    self.assertEqual(review["state"], change["state"])

                    _, wrong_day = self._http(server.server_port, "/api/repair", {
                        "day": dates.activity_days[1].isoformat(), "message": "the museum closed temporarily",
                    }, cookie, expected_status=422)
                    self.assertIn(dates.activity_days[0].isoformat(), wrong_day["message"])
                    self.assertEqual(wrong_day["state"], change["state"])
                    _, closure = self._http(server.server_port, "/api/repair", {
                        "day": dates.activity_days[0].isoformat(), "message": "the museum closed temporarily",
                    }, cookie)
                    closed = closure["state"]["draft"]["trip"]
                    self.assertEqual(closed["days"][0]["stops"], [])
                    self.assertEqual(closed["days"][1], pending["trip"]["days"][1])
                    self.assertEqual(closed["transfers"], pending["trip"]["transfers"])
                    self.assertEqual(closed["changes"][0]["after"], "Removed · reported closed")
                    self.assertEqual(len(closure["state"]["approved"]["days"][0]["stops"]), 1)
                    self.assertEqual(repair_model.call_count, 4)
                    self._http(server.server_port, "/api/approve", {"draft_id": closure["state"]["draft"]["id"]}, cookie)
                    _, saved_review = self._http(server.server_port, "/api/plan", {"message": "What changed?"}, cookie)
                    self.assertEqual(trip_model.call_count, 2)
                    self.assertEqual(len(saved_review["change_facts"]), 1)
                    self.assertIn("Removed Museum", saved_review["change_facts"][0])
                finally:
                    server.shutdown()
                    worker.join(5)

    def test_live_website_asks_origin_and_resumes_the_original_ten_day_request(self) -> None:
        source = Source("Test provider", "https://example.invalid/bogota")
        city = Destination("Bogotá", "Colombia", 4.71, -74.07, "America/Bogota", source)
        stops = tuple(Listing(f"stop-{i}", f"Visit {i}", "attraction", (4.71 + i / 1000, -74.07),
                              (source,), hours="Daily 09:00-18:00") for i in range(8))
        research = Research(city, stops, (), None, (), None, None, (source,), ())
        settings = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")
        original = "a march 10 days trip to Bogota"

        def routes(points, *, driving):
            return {key: {other: 15 if key != other else 0 for other in points} for key in points}, source

        def completion(settings, instructions, user_data):
            payload = json.loads(user_data)
            if payload["text"] == "What changed?":
                return {"type": "review_changes", "highlights": []}
            if payload["text"] == "Boston":
                self.assertEqual(payload["clarification_field"], "origin")
                self.assertEqual(payload["earlier_messages"], [original])
            return {"city": "Bogotá", "origin": "Boston", "activity_days": 2}

        with (
            patch("fia.live.intake.chat_completion", side_effect=completion) as model,
            patch("fia.live.planner.research_trip", return_value=research) as providers,
            patch("fia.live.planner.research_visits", return_value={}),
            patch("fia.live.planner.route_matrix", side_effect=routes),
            patch.object(DemoHandler, "log_message"),
            DemoServer(0, live_settings=settings) as server,
        ):
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                cookie, review = self._http(server.server_port, "/api/plan", {"message": "What changed?"})
                self.assertIn("isn't an earlier itinerary", review["message"])
                model.assert_called_once()
                _, question = self._http(server.server_port, "/api/plan", {"message": original}, cookie)
                self.assertEqual(question["question"], "origin")
                self.assertIsNone(question["state"]["draft"])
                providers.assert_not_called()
                _, plan = self._http(server.server_port, "/api/plan", {"message": "Boston"}, cookie)
                self.assertEqual(model.call_count, 3)
                providers.assert_called_once()
                self.assertIsNone(plan["state"]["follow_up"])
                trip = plan["state"]["draft"]["trip"]
                self.assertEqual((trip["origin"], trip["trip_days"], trip["nights"]), ("Boston", 10, 9))
                self.assertTrue(trip["flexible_dates"])
                self.assertEqual([len(day["stops"]) for day in trip["days"]], [1] * 8)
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
