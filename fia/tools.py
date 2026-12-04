import re
from collections.abc import Mapping
from dataclasses import dataclass, replace

from fia.contracts import Change, DelayEvent, Notice, Place, Plan, RequestError, Stop, VerifiedPlan
from fia.data import TripData
from fia.data.catalog import Catalog
from fia.repair import remove_closed_visit, shift_today
from fia.solver import schedule
from fia.verifier import verify_itinerary


@dataclass(frozen=True)
class ResolvedWishlist:
    places: tuple[Place, ...]
    must_do_ids: frozenset[str]
    notices: tuple[Notice, ...]


class ItineraryTools:
    def __init__(self, data: TripData) -> None:
        self.data = data
        self.catalog = Catalog(data.places)

    def resolve_places(
        self,
        entries: tuple[str, ...],
        must_do: str,
        confirmations: Mapping[str, str],
    ) -> ResolvedWishlist:
        places = {}
        notices = []
        for entry in dict.fromkeys(entries):
            place = self.catalog.resolve(entry, confirmations.get(entry))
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
            place = self.catalog.resolve(entry, confirmations.get(entry))
            if place is None:
                message = f'The Lisbon demo catalog has no match for the required stop "{entry}".'
            elif place.permanently_closed:
                message = f'The required stop "{place.name}" is marked permanently closed in the Lisbon demo catalog.'
            elif place.id not in places:
                message = f'Add "{place.name}" to the wishlist before marking it as required.'
            else:
                required.add(place.id)
                continue
            raise RequestError(message, notices=tuple(notices))

        if not places:
            raise RequestError("The wishlist has no available demo places.", notices=tuple(notices))
        return ResolvedWishlist(tuple(places.values()), frozenset(required), tuple(notices))

    def build_verified_plan(self, wishlist: ResolvedWishlist) -> VerifiedPlan:
        plan = schedule(wishlist.places, self.data, wishlist.must_do_ids)
        violations = verify_itinerary(plan, self.data, wishlist.must_do_ids)
        if violations:
            raise RequestError(
                "The scheduler could not build a verified itinerary.",
                notices=wishlist.notices,
                violations=violations,
            )
        if not plan.stops:
            raise RequestError("The scheduler could not fit any visits within the demo windows.", notices=wishlist.notices)

        placed_ids = {stop.place_id for stop in plan.stops}
        unscheduled = tuple(
            Notice("unscheduled", place.name, "No slot fit its hours, visit length, transfers, and weather in this draft.")
            for place in wishlist.places if place.id not in placed_ids
        )
        return VerifiedPlan(plan, wishlist.must_do_ids, wishlist.notices + unscheduled)

    def preview_delay(self, approved: VerifiedPlan, event: DelayEvent) -> VerifiedPlan:
        candidate, context = shift_today(approved.plan, self.data, event)
        violations = verify_itinerary(candidate, self.data, approved.must_do_ids, context)
        if violations:
            raise RequestError("This delay could not be repaired in today's existing order.", violations=violations)

        changes = tuple(
            Change(before, after)
            for before, after in zip(approved.plan.stops, candidate.stops, strict=True)
            if before != after
        )
        return VerifiedPlan(candidate, approved.must_do_ids, approved.notices, changes, delay_minutes=event.minutes)

    def _check_closure(self, approved: VerifiedPlan, place_id: str) -> None:
        if place_id in approved.must_do_ids:
            name = self.data.places[place_id].name
            raise RequestError(f"{name} is a must-do. Choose another date or revise the must-do before removing it.")

    def preview_closure(self, approved: VerifiedPlan, place_id: str) -> VerifiedPlan:
        self._check_closure(approved, place_id)
        candidate, context = remove_closed_visit(approved.plan, self.data, place_id)
        violations = verify_itinerary(candidate, self.data, approved.must_do_ids, context)
        if violations:
            raise RequestError("Removing this stop would leave a conflict in the remaining itinerary.", violations=violations)
        return VerifiedPlan(candidate, approved.must_do_ids, approved.notices)

    def preview_replacement(self, approved: VerifiedPlan, closed: Stop, replacement: Place) -> VerifiedPlan | None:
        self._check_closure(approved, closed.place_id)
        remaining, context = remove_closed_visit(approved.plan, self.data, closed.place_id)
        if any(stop.place_id == replacement.id for stop in approved.plan.stops):
            return None
        day = closed.day
        bounds = self.data.days[day]
        earlier = max((stop for stop in remaining.stops if stop.day == day and stop.start < closed.start),
                      key=lambda stop: stop.start, default=None)
        later = min((stop for stop in remaining.stops if stop.day == day and stop.start > closed.start),
                    key=lambda stop: stop.start, default=None)
        origin = earlier.place_id if earlier else self.data.origin_id
        destination = later.place_id if later else self.data.destination_id
        earliest = (earlier.end if earlier else bounds.start) + self.data.transfer_time(origin, replacement.id)
        if earlier is None or earlier.start <= context.clock.minute:
            earliest = max(earliest, context.departure + self.data.transfer_time(context.location_id, replacement.id))
        latest_end = (later.start if later else bounds.end) - self.data.transfer_time(replacement.id, destination)
        context = replace(context, replacement=(closed.place_id, replacement.id))
        starts = (
            start for window in replacement.hours.get(day, ())
            for start in range(max(earliest, window.start, context.clock.minute + 1),
                               min(latest_end, window.end) - replacement.duration + 1)
            if not replacement.outdoor or not any(rain.overlaps(start, start + replacement.duration) for rain in self.data.rain[day])
        )
        start = min(starts, key=lambda minute: (abs(minute - closed.start), minute), default=None)
        if start is None:
            return None
        new_stop = Stop(replacement.id, day, start, start + replacement.duration)
        candidate = Plan(tuple(new_stop if stop == closed else stop for stop in approved.plan.stops))
        if verify_itinerary(candidate, self.data, approved.must_do_ids, context):
            return None
        return VerifiedPlan(candidate, approved.must_do_ids, approved.notices)
