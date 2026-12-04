import json
import unittest
from datetime import date
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from fia.contracts import RequestError
from fia.live.intake import RoutePlace, decode_brief, select_dates
from fia.live.planner import plan_live, result_payload
from fia.live.research import Destination, Listing, Research, Source, _excursion_listings, guide_listings
from fia.live.routes import discover_route, split_stays
from fia.llm.parley import ParleySettings


TODAY = date(2026, 12, 4)
SETTINGS = ParleySettings("https://parley.api.mit.edu/v1", "test-key", "test-model")


class RouteTests(unittest.TestCase):
    def test_named_cities_keep_their_order_and_the_calendar_has_room_for_transfers(self) -> None:
        raw = {"cities": [{"name": "Bogotá", "country_code": "CO"}, {"name": "Medellín", "country_code": "CO"},
                           {"name": "Cartagena", "country_code": "CO"}], "origin": "Boston", "month": "2027-03", "trip_days": 10}
        brief = decode_brief(raw, "A 10-day trip from Boston to Bogota, Medellin, then Cartagena.", TODAY)
        route, sources = discover_route(brief, SETTINGS)
        dates = select_dates(brief, TODAY, route_stops=len(route))
        stays = split_stays(route, dates)
        self.assertEqual([stay.city.name for stay in stays], ["Bogotá", "Medellín", "Cartagena"])
        self.assertEqual([len(stay.activity_days) for stay in stays], [2, 2, 2])
        self.assertEqual(sources, ())
        for first, second in zip(stays, stays[1:]):
            self.assertEqual(first.checkout, second.checkin)
            self.assertLess(first.activity_days[-1], first.checkout)
            self.assertLess(second.checkin, second.activity_days[0])

    def test_country_candidates_come_from_live_guides_and_cover_each_country(self) -> None:
        pages = {
            "Peru": "== Cities ==\n* [[Lima]] — the capital\n*{{marker|name=[[Cuzco]]|lat=-13.5}} — base for Inca sites\n== Other destinations ==\n* [[Machu Picchu]] — a site",
            "Bolivia": "==Cities==\n* [[La Paz (Bolivia)|La Paz]] — the administrative capital\n* [[Sucre]] — a historic city",
        }
        raw = {"countries": [{"name": "Peru", "country_code": "PE"}, {"name": "Bolivia", "country_code": "BO"}],
               "origin": "Boston", "trip_days": 10}
        brief = decode_brief(raw, "A 10-day trip to Peru and Bolivia from Boston.", TODAY)

        def choose(settings, prompt, data):
            names = {item["name"]: item["id"] for item in json.loads(data)["candidates"]}
            self.assertNotIn("Machu Picchu", names)
            return {"city_ids": [names["Cuzco"], names["La Paz"]]}

        with patch("fia.live.routes._guide_page", side_effect=lambda name: (name, pages[name])) as guide:
            with patch("fia.live.routes.chat_completion", side_effect=choose):
                route, sources = discover_route(brief, SETTINGS)
            self.assertEqual(guide.call_count, 2)
        self.assertEqual(route, (RoutePlace("Cuzco", "PE"), RoutePlace("La Paz", "BO")))
        self.assertEqual(len(sources), 2)

    def test_14_calendar_day_limit_and_insufficient_transfer_time(self) -> None:
        raw = {"cities": [{"name": "Lima"}, {"name": "Cusco"}], "origin": "Boston"}
        for wording in ("a 15-day trip", "a 14-night trip"):
            with self.assertRaisesRegex(RequestError, "up to 14 calendar days"):
                decode_brief(raw, f"{wording} to Lima and Cusco from Boston", TODAY)
        brief = decode_brief(raw, "A 4-day trip to Lima and Cusco from Boston", TODAY)
        with self.assertRaisesRegex(RequestError, "a day between cities"):
            select_dates(brief, TODAY, route_stops=2)

    def test_sourced_visit_lengths_excursion_and_dinner_share_the_trip_without_overlaps(self) -> None:
        source = Source("Test guide", "https://example.test/guide")
        raw = {"cities": [{"name": "Lima", "country_code": "PE"}, {"name": "Cusco", "country_code": "PE"}],
               "month": "2027-03", "origin": "Boston", "must_do": ["Machu Picchu"]}
        brief = decode_brief(raw, "14-day trip from Boston to Lima and Cusco with Machu Picchu.", TODAY)
        museum = guide_listings("Lima", "{{see|name=Art Museum|lat=-12.03|long=-77.02|hours=Daily 09:00-17:00|content=Allow 1.5–2 hours for the visit.}} ")[0]
        self.assertEqual(museum.visit_minutes, 120)
        with patch("fia.live.research._guide_page", return_value=("Machu Picchu", "\n".join((
            "==Get in==", "Take the train from [[Cusco]] on a day trip. See [https://example.test/tickets the official website].",
            "==See==", "A 2-hour guided tour covers the main site.",
        )))):
            excursions = _excursion_listings("Cusco", "==Go next==\n* [[Machu Picchu]] — famous ruins", ("Machu Picchu",))
        self.assertEqual(len(excursions), 1)
        self.assertEqual(excursions[0].visit_minutes, 120)

        def providers(request, checkin, checkout, today):
            coordinates = (-12.03, -77.02) if request.city == "Lima" else (-13.51, -71.97)
            destination = Destination(request.city, "Peru", *coordinates, "America/Lima", source)
            hotel = Listing(f"hotel-{request.city}", "Test Hotel", "hotel", coordinates, (source,))
            dining = tuple(Listing(f"dinner-{i}", f"Dinner {i}", "dining", coordinates, (source,), hours=hours)
                           for i, hours in enumerate(("Daily 17:00-22:00", "Mo-Su 12:00-14:00, 19:00-23:00", "Daily 19:00-02:00", "Daily 11:00-16:00")))
            unrelated_match = Listing("osm:node/12", "Machu Picchu", "attraction", coordinates, (source,))
            return Research(destination, (museum, unrelated_match) if request.city == "Lima" else (), (hotel,), None, (), None, None,
                            (source,), (), dining, tuple(excursions) if request.city == "Cusco" else ())

        def routes(points, *, driving):
            return {origin: {other: 10 if origin != other else 0 for other in points} for origin in points}, source

        with (
            patch("fia.live.planner.research_trip", side_effect=providers),
            patch("fia.live.planner.route_matrix", side_effect=routes),
            patch("fia.live.planner.research_visits", return_value={}),
        ):
            trip = result_payload(plan_live(brief, SETTINGS, TODAY))
        self.assertEqual(trip["trip_days"], 14)
        transfer = next(item for item in trip["transfers"] if item.get("kind") == "intercity")
        self.assertNotIn(transfer["day"], {day["date"] for day in trip["days"]})
        self.assertEqual(trip["stays"][0]["checkout"], transfer["day"])
        cusco_rates = parse_qs(urlsplit(trip["stays"][1]["hotels"][0]["rates"]).query)
        self.assertEqual(cusco_rates["checkin"], [transfer["day"]])
        excursion_day = next(day for day in trip["days"] if day["excursion"])
        self.assertEqual(excursion_day["excursion"]["name"], "Machu Picchu")
        self.assertFalse(any("Machu Picchu" in warning for warning in trip["warnings"]))
        self.assertFalse(any(stop["name"] == "Machu Picchu" for day in trip["days"] for stop in day["stops"]))
        self.assertEqual(excursion_day["stops"], [])
        self.assertIsNone(excursion_day["evening"])
        museum_day = next(day for day in trip["days"] if day["stops"])
        self.assertEqual(museum_day["stops"][0]["visit_minutes"], 120)
        self.assertTrue(museum_day["free_time"])
        self.assertEqual({option["name"] for option in museum_day["evening"]["options"]}, {"Dinner 0", "Dinner 1", "Dinner 2"})
