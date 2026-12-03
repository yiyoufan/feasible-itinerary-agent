import unittest
from dataclasses import replace
from datetime import date

from fia.contracts import Plan, RepairContext, Stop
from fia.data import load_lisbon
from fia.verifier import verify_itinerary


class VerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = load_lisbon()
        self.first_day = date(2026, 12, 10)
        self.second_day = date(2026, 12, 11)
        self.monastery = Stop("jeronimos", self.first_day, 572, 632)
        self.castle = Stop("castle", self.first_day, 710, 785)
        self.market = Stop("market", self.first_day, 920, 980, pinned=True)
        self.museum = Stop("tile-museum", self.second_day, 600, 675)
        self.plan = Plan((self.monastery, self.castle, self.market, self.museum))
        self.required = frozenset({self.castle.place_id})

    def codes(self, plan: Plan, repair: RepairContext | None = None) -> set[str]:
        return {violation.code for violation in verify_itinerary(plan, self.data, self.required, repair)}

    def test_passes_independently_constructed_plan(self) -> None:
        self.assertEqual(self.codes(self.plan), set())

    def test_rejects_unknown_and_permanently_closed_places(self) -> None:
        for place_id, code in (("atlantis", "UNKNOWN_PLACE"), ("old-ribeira", "PLACE_CLOSED")):
            with self.subTest(place_id=place_id):
                invalid = Plan((*self.plan.stops, Stop(place_id, self.second_day, 750, 795)))
                self.assertEqual(self.codes(invalid), {code})

    def test_rejects_a_visit_on_the_wrong_weekday(self) -> None:
        invalid = Plan((*self.plan.stops[:-1], replace(self.museum, day=self.first_day)))
        self.assertIn("OUTSIDE_HOURS", self.codes(invalid))

    def test_counts_the_ten_minute_transfer_buffer(self) -> None:
        later_monastery = replace(self.monastery, start=622, end=682)
        invalid = Plan((later_monastery, *self.plan.stops[1:]))
        self.assertEqual(self.codes(invalid), {"TRANSFER_TOO_SHORT"})

    def test_rejects_outdoor_visit_that_starts_before_rain_and_ends_inside_it(self) -> None:
        invalid = Plan((replace(self.castle, start=940, end=1015),))
        self.assertEqual(self.codes(invalid), {"RAIN_CONFLICT"})

    def test_rejects_missing_required_stop(self) -> None:
        invalid = Plan((self.monastery, self.market, self.museum))
        self.assertEqual(self.codes(invalid), {"MUST_DO_MISSING"})

    def test_rejects_changes_to_started_pinned_and_other_day_stops(self) -> None:
        context = RepairContext(self.plan, self.data.clock, "jeronimos", self.data.clock.minute)
        cases = (
            (self.monastery, "FROZEN_STOP_CHANGED"),
            (self.museum, "FROZEN_STOP_CHANGED"),
            (self.market, "PINNED_STOP_CHANGED"),
        )
        for original, code in cases:
            with self.subTest(place=original.place_id):
                moved = replace(original, start=original.start + 5, end=original.end + 5)
                invalid = Plan(tuple(moved if stop == original else stop for stop in self.plan.stops))
                self.assertIn(code, self.codes(invalid, context))
