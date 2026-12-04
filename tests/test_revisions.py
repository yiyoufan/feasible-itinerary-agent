import json
import unittest
from datetime import date, timedelta
from http.client import HTTPConnection
from threading import Thread
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fia.data import TRANSFER_BUFFER_MINUTES
from fia.llm.parley import ParleySettings
from fia.live.intake import RoutePlace, TripRequest, select_dates
from fia.live.planner import enrich_visits, make_plan, rental_change_facts, result_payload
from fia.live.research import Destination, Listing, MetroLine, Research, RouteTimes, Source, distance_km
from fia.live.revisions import DayRevision, RouteRevision, apply_revision
from fia.live.transport import choose_journeys
from fia.live.visits import Evidence, _choose_duration, _search_results, _values
from fia.web import DemoHandler, DemoServer


SETTINGS = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")
SOURCE = Source("Test evidence", "https://example.test/evidence")


def city_research(name: str, country: str, code: str) -> Research:
    city = Destination(name, country, 4.7, -74.0, "UTC", SOURCE, code)
    places = (
        Listing(f"{name}-gallery", "Gallery", "attraction", (4.71, -74.0), (SOURCE,), hours="Daily 09:00-18:00"),
        Listing(f"{name}-market", "Market", "attraction", (4.701, -74.0), (SOURCE,), hours="Daily 09:00-18:00"),
        Listing(f"{name}-reserve", "Nature reserve", "nature", (4.86, -74.0), (SOURCE,), outdoor=True, hours="Daily 09:00-18:00"),
    )
    return Research(city, places, (), None, (), None, None, (SOURCE,), ())


def mock_routes(points, *, driving):
    distances = {key: {other: distance_km(start, end) for other, end in points.items()} for key, start in points.items()}
    times = {key: {other: round(km * (3 if driving else 15)) for other, km in row.items()} for key, row in distances.items()}
    return RouteTimes(times, distances), SOURCE


class TravelAndVisitTests(unittest.TestCase):
    def test_journeys_select_walk_metro_rideshare_and_rental_with_distances(self) -> None:
        points = {"base": (0, 0), "near": (0, .004), "rail": (0, .05), "far": (0, .15)}
        line = MetroLine("A", (("First station", points["base"]), ("Second station", points["rail"])), SOURCE)
        walking = mock_routes(points, driving=False)
        driving = mock_routes(points, driving=True)
        items = choose_journeys(points, walking, driving, (line,)).journeys["base"]
        self.assertEqual((items["near"].mode, items["rail"].mode, items["far"].mode), ("Walk", "Metro", "Taxi / rideshare"))
        self.assertEqual(items["near"].distance_kind, "route")
        self.assertEqual(items["rail"].source, SOURCE)
        self.assertGreater(items["far"].kilometers, 10)
        self.assertEqual(choose_journeys(points, walking, driving, (), rental=True).journeys["base"]["far"].mode, "Rental car")

    def test_search_extracts_the_result_page_and_duration_requires_verbatim_evidence(self) -> None:
        html = """<tr><td><a class='result-link' href='//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.test%2Fvisit'>Museum</a></td></tr>
        <tr><td class='result-snippet'>La visita dura hora y media o dos horas.</td></tr>"""
        with patch("fia.live.visits._fetch", return_value=html.encode()):
            results = _search_results("museum visit length")
        source, text = results[0]
        self.assertEqual(source.url, "https://example.test/visit")
        self.assertEqual(_values(text), {90, 120})
        self.assertEqual(_values("El recorrido le tomará como mínimo 1:30 horas."), {90})
        place = city_research("Test City", "Test Country", "CO").places[0]
        evidence = [Evidence(source, text, True)]
        info = {"source": 1, "minutes": 90, "evidence": "La visita dura hora y media o dos horas."}
        self.assertEqual(_choose_duration(place, evidence, info).visit_minutes, 90)
        self.assertIsNone(_choose_duration(place, evidence, {**info, "minutes": 99}).visit_minutes)
        self.assertIsNone(_choose_duration(place, evidence, {**info, "evidence": "A different visit lasts 90 minutes."}).visit_minutes)

    def test_online_visit_length_is_used_in_the_verified_itinerary(self) -> None:
        today = date.today()
        request = TripRequest("Test City", local_only=True, activity_days=1, arrival_date=today + timedelta(days=12))
        research = city_research("Test City", "Test Country", "CO")

        def publish(items, settings):
            return {key: _choose_duration(place, [Evidence(SOURCE, "The tour takes 135 minutes.")],
                                          {"source": 1, "minutes": 135, "evidence": "The tour takes 135 minutes."})
                    for key, (_, place) in items.items()}

        with (patch("fia.live.planner.route_matrix", side_effect=mock_routes),
              patch("fia.live.planner.research_visits", side_effect=publish)):
            itinerary = make_plan(request, select_dates(request, today), research, SETTINGS.model)
            output = result_payload(enrich_visits(itinerary, SETTINGS))
        day = output["days"][0]
        self.assertTrue(day["stops"])
        self.assertTrue(all(stop["visit_minutes"] == 135 and stop["duration_source"]["url"] == SOURCE.url for stop in day["stops"]))
        self.assertEqual(len(day["legs"]), len(day["stops"]) + 1)
        for leg in day["legs"]:
            self.assertEqual(leg["allow_minutes"] - leg["minutes"], TRANSFER_BUFFER_MINUTES)


class RevisionTests(unittest.TestCase):
    def test_guadalajara_friday_driving_moves_pickup_and_rechecks_cap(self) -> None:
        today = date.today()
        friday = today + timedelta(days=(4 - today.weekday()) % 7 + 28)
        saturday = friday + timedelta(days=1)
        request = TripRequest("Guadalajara", local_only=True, activity_days=2, arrival_date=friday,
                              nature_day=True, rental_car=True, rental_total_usd=80)
        research = city_research("Guadalajara", "Mexico", "MX")
        research = Research(research.destination, (*research.places,
            Listing("second-reserve", "Second reserve", "nature", (4.85, -74.0), (SOURCE,), outdoor=True, hours="Daily 09:00-18:00")),
            (), None, (), None, None, (SOURCE,), ())
        with (patch("fia.live.planner.route_matrix", side_effect=mock_routes),
              patch("fia.live.planner.research_visits", return_value={})):
            before = make_plan(request, select_dates(request, today), research, SETTINGS.model)
            revised = apply_revision(before, DayRevision(friday, "nature", "rental", None), SETTINGS, today)
        old, new = before.offers[0], revised.offers[0]
        friday_result = next(day for day in result_payload(revised)["days"] if day["date"] == friday.isoformat())
        self.assertEqual(old["pickup"], saturday.isoformat())
        self.assertEqual(new["pickup"], friday.isoformat())
        self.assertEqual(new["return"], saturday.isoformat())
        self.assertEqual(new["ready_by"], friday_result["legs"][0]["start"])
        self.assertIn(f"pickup {friday} before {new['ready_by']}", parse_qs(urlsplit(new["url"]).query)["q"][0])
        self.assertIn("Recheck the $80 rental cap for the revised dates.", rental_change_facts(before, revised))
        self.assertEqual(before.days[1], revised.days[1])

    def test_nature_day_revision_requires_approval_and_keeps_other_day(self) -> None:
        today = date.today()
        request = TripRequest("Test City", local_only=True, activity_days=2, arrival_date=today + timedelta(days=12))
        dates = select_dates(request, today)

        def revision_reply(settings, prompt, data):
            context = json.loads(data)
            self.assertEqual(context["selected_day"], dates.activity_days[-1].isoformat())
            self.assertEqual(context["days"][-1]["city"], "Test City")
            return {"type": "change_day", "day": 2, "theme": "nature"}

        with (
            patch("fia.live.planner.route_matrix", side_effect=mock_routes),
            patch("fia.live.planner.research_visits", return_value={}),
            patch("fia.live.revisions.chat_completion", side_effect=revision_reply) as model,
            patch("fia.web.trip_completion", return_value={"city": "Test City"}),
            patch.object(DemoHandler, "log_message"),
            DemoServer(0, live_settings=SETTINGS) as server,
        ):
            original = make_plan(request, dates, city_research("Test City", "Test Country", "CO"), SETTINGS.model)
            with patch("fia.web.plan_live", return_value=original):
                worker = Thread(target=server.serve_forever, daemon=True)
                worker.start()
                try:
                    cookie, initial = self._post(server.server_port, "/api/plan", {"message": "Test City"})
                    draft_id = initial["state"]["draft"]["id"]
                    _, saved = self._post(server.server_port, "/api/approve", {"draft_id": draft_id}, cookie)
                    selected = dates.activity_days[-1].isoformat()
                    _, preview = self._post(server.server_port, "/api/revise", {
                        "message": "Make this a nature day", "date": selected, "version_id": draft_id,
                    }, cookie)
                    model.assert_called_once()
                    self.assertEqual(preview["state"]["draft"]["kind"], "revision")
                    before = saved["state"]["approved"]
                    after = preview["state"]["draft"]["trip"]
                    self.assertEqual(before, preview["state"]["approved"])
                    self.assertEqual(before["days"][0], after["days"][0])
                    self.assertEqual(after["days"][1]["label"], "Nature day")
                    self.assertEqual(after["days"][1]["stops"][0]["name"], "Nature reserve")
                    self.assertEqual(after["days"][1]["legs"][0]["mode"], "Taxi / rideshare")
                finally:
                    server.shutdown()
                    worker.join(5)

    def test_city_and_country_revisions_keep_other_city_dates_and_visits(self) -> None:
        today = date.today()
        request = TripRequest("First", local_only=True, trip_days=6, activity_days=6, arrival_date=today + timedelta(days=10))
        dates = select_dates(request, today, route_stops=2)
        first = city_research("First", "Peru", "PE")
        second = city_research("Second", "Bolivia", "BO")
        replacement = city_research("Third", "Ecuador", "EC")
        with (
            patch("fia.live.planner.route_matrix", side_effect=mock_routes),
            patch("fia.live.planner.research_trip", return_value=replacement) as providers,
            patch("fia.live.planner.research_visits", return_value={}),
            patch("fia.live.revisions.discover_route", return_value=((RoutePlace("Third", "EC"),), (SOURCE,))) as discover,
        ):
            original = make_plan(request, dates, (first, second), SETTINGS.model)
            for country, name in ((False, "Third"), (True, "Ecuador")):
                changed = apply_revision(original, RouteRevision((1,), RoutePlace(name, "EC"), country), SETTINGS, today)
                self.assertEqual([stay.dates.city.name for stay in changed.stays], ["First", "Third"])
                self.assertEqual((changed.dates.arrival, changed.dates.departure), (dates.arrival, dates.departure))
                self.assertEqual([day for day in changed.days if day.stay_index == 0], [day for day in original.days if day.stay_index == 0])
            discover.assert_called_once()
            self.assertEqual([call.args[0].city for call in providers.call_args_list], ["Third", "Third"])

    def _post(self, port, endpoint, body, cookie=""):
        connection = HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            connection.request("POST", endpoint, json.dumps(body), {"Content-Type": "application/json", "Cookie": cookie})
            response = connection.getresponse()
            payload = json.load(response)
            self.assertEqual(response.status, 200, payload)
            return (response.getheader("Set-Cookie") or cookie).split(";", 1)[0], payload
        finally:
            connection.close()
