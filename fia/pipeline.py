import re
from collections.abc import Mapping

from fia.contracts import Change, Notice, RequestError, VerifiedPlan
from fia.data import TripData
from fia.data.catalog import Catalog
from fia.llm import FixtureParser, TextParser
from fia.repair import shift_today
from fia.solver import schedule
from fia.verifier import verify_itinerary


MAX_WISHLIST_CHARS = 4_000
MAX_WISHLIST_ENTRIES = 20
MAX_MUST_DO_CHARS = 500
MAX_DELAY_CHARS = 200


class ItineraryPipeline:
    def __init__(self, data: TripData, parser: TextParser | None = None) -> None:
        self.data = data
        self.parser = parser if parser is not None else FixtureParser()
        self.catalog = Catalog(data.places)

    def plan(
        self,
        wishlist: str,
        must_do: str = "",
        confirmations: Mapping[str, str] | None = None,
    ) -> VerifiedPlan:
        if len(wishlist) > MAX_WISHLIST_CHARS or len(must_do) > MAX_MUST_DO_CHARS:
            raise RequestError("Shorten the wishlist or must-do field and try again.")
        entries = self.parser.wishlist_entries(wishlist)
        if not entries:
            raise RequestError("Enter at least one place in your wishlist.")
        if len(entries) > MAX_WISHLIST_ENTRIES:
            raise RequestError(f"Enter up to {MAX_WISHLIST_ENTRIES} places, one per line.")

        confirmed = confirmations or {}
        places = {}
        notices = []
        for entry in dict.fromkeys(entries):
            place = self.catalog.resolve(entry, confirmed.get(entry))
            if place is None:
                notices.append(Notice("unknown", entry, "No match in the Lisbon demo catalog."))
            elif place.permanently_closed:
                notices.append(Notice("closed", place.name, "Marked permanently closed in the demo catalog."))
            else:
                places[place.id] = place

        required = {place.id for place in places.values() if place.pinned}
        for entry in (part.strip() for part in re.split(r"[\n,]", must_do)):
            if not entry:
                continue
            place = self.catalog.resolve(entry, confirmed.get(entry))
            if place is None or place.id not in places:
                raise RequestError(
                    f'Add "{entry}" as an available place in your wishlist to require it.',
                    notices=tuple(notices),
                )
            required.add(place.id)

        if not places:
            raise RequestError("The wishlist has no available demo places.", notices=tuple(notices))

        must_do_ids = frozenset(required)
        plan = schedule(places.values(), self.data, must_do_ids)
        violations = verify_itinerary(plan, self.data, must_do_ids)
        if violations:
            raise RequestError(
                "The scheduler could not build a verified itinerary.",
                notices=tuple(notices),
                violations=violations,
            )
        if not plan.stops:
            raise RequestError("The scheduler could not fit any visits within the demo windows.", notices=tuple(notices))

        placed_ids = {stop.place_id for stop in plan.stops}
        for place in places.values():
            if place.id not in placed_ids:
                notices.append(Notice(
                    "unscheduled", place.name, "No slot fit its hours, visit length, transfers, and weather in this draft."
                ))
        return VerifiedPlan(plan, must_do_ids, tuple(notices))

    def repair(self, approved: VerifiedPlan, message: str) -> VerifiedPlan:
        if len(message) > MAX_DELAY_CHARS:
            raise RequestError("Describe the delay in 200 characters or fewer.")
        event = self.parser.delay_event(message)
        if type(event.minutes) is not int or not 0 < event.minutes <= 24 * 60:
            raise RequestError("Enter a delay between 1 minute and 24 hours.")

        candidate, context = shift_today(approved.plan, self.data, event)
        violations = verify_itinerary(candidate, self.data, approved.must_do_ids, context)
        if violations:
            raise RequestError("This delay could not be repaired in today's existing order.", violations=violations)

        changes = tuple(
            Change(before, after)
            for before, after in zip(approved.plan.stops, candidate.stops, strict=True)
            if before != after
        )
        return VerifiedPlan(candidate, approved.must_do_ids, approved.notices, changes)
