from collections import defaultdict

from fia.contracts import Plan, RepairContext, Stop, Violation, clock_time
from fia.data import TripData


def verify_itinerary(
    plan: Plan,
    data: TripData,
    must_do_ids: frozenset[str],
    repair: RepairContext | None = None,
) -> tuple[Violation, ...]:
    """Check a candidate against the input facts, independently of its scheduler."""
    violations = []
    seen = set()
    stops_by_day = defaultdict(list)
    for stop in plan.stops:
        place_id = stop.place_id
        if place_id in seen:
            violations.append(Violation("DUPLICATE_STOP", place_id, "A place appears twice."))
        seen.add(place_id)

        place = data.places.get(place_id)
        if place is None:
            violations.append(Violation("UNKNOWN_PLACE", place_id, "A stop has no catalog entry."))
            continue
        if place.permanently_closed:
            violations.append(Violation("PLACE_CLOSED", place_id, f"{place.name} is closed."))
            continue

        bounds = data.days.get(stop.day)
        if bounds is None or not bounds.contains(stop.start, stop.end):
            violations.append(Violation("OUTSIDE_DAY", place_id, f"{place.name} is outside trip hours."))
            continue
        stops_by_day[stop.day].append(stop)

        if stop.end - stop.start != place.duration:
            violations.append(Violation("VISIT_DURATION", place_id, f"{place.name} needs {place.duration} minutes."))
        if not any(window.contains(stop.start, stop.end) for window in place.hours.get(stop.day, ())):
            violations.append(Violation("OUTSIDE_HOURS", place_id, f"The visit to {place.name} falls outside its opening hours."))
        if place.outdoor and any(window.overlaps(stop.start, stop.end) for window in data.rain[stop.day]):
            violations.append(Violation("RAIN_CONFLICT", place_id, f"The visit to {place.name} overlaps a rainy period."))
        if repair is None and place.pinned != stop.pinned:
            violations.append(Violation("PINNED_STOP_CHANGED", place_id, f"The booking status for {place.name} changed."))

    for day, stops in stops_by_day.items():
        stops.sort(key=lambda stop: stop.start)
        violations.extend(_transfer_violations(stops, data))

    for place_id in sorted(must_do_ids - seen):
        place = data.places.get(place_id)
        name = place.name if place else place_id
        violations.append(Violation("MUST_DO_MISSING", place_id, f"The required stop {name} could not fit."))

    if repair is not None:
        violations.extend(_repair_violations(plan, data, repair, stops_by_day.get(repair.clock.day, [])))
    return tuple(violations)


def _transfer_violations(stops: list[Stop], data: TripData) -> list[Violation]:
    bounds = data.days[stops[0].day]
    previous_id, previous_end = data.origin_id, bounds.start
    violations = []
    for stop in stops:
        required = data.transfer_time(previous_id, stop.place_id)
        if stop.start - previous_end < required:
            name = data.places[stop.place_id].name
            violations.append(Violation(
                "TRANSFER_TOO_SHORT", stop.place_id, f"Allow {required} minutes to get to {name}, including the buffer."
            ))
        previous_id, previous_end = stop.place_id, stop.end

    if bounds.end - previous_end < data.transfer_time(previous_id, data.destination_id):
        violations.append(Violation("RETURN_TOO_LATE", previous_id, "The final transfer runs past the end of the day."))
    return violations


def _repair_violations(
    plan: Plan, data: TripData, repair: RepairContext, today: list[Stop]
) -> list[Violation]:
    def frozen(stops: tuple[Stop, ...]) -> dict[str, Stop]:
        return {
            stop.place_id: stop for stop in stops
            if stop.day != repair.clock.day or stop.start <= repair.clock.minute
        }

    before, after = frozen(repair.previous.stops), frozen(plan.stops)
    violations = []
    for place_id in sorted(before.keys() | after.keys()):
        if before.get(place_id) != after.get(place_id):
            place = data.places.get(place_id)
            name = place.name if place else place_id
            violations.append(Violation("FROZEN_STOP_CHANGED", place_id, f"{name} is outside today's remaining stops."))

    updated = {stop.place_id: stop for stop in plan.stops}
    for old_stop in repair.previous.stops:
        if old_stop.pinned and updated.get(old_stop.place_id) != old_stop:
            name = data.places[old_stop.place_id].name
            violations.append(Violation("PINNED_STOP_CHANGED", old_stop.place_id, f"{name} has a fixed booking."))

    original_today = sorted(
        (stop for stop in repair.previous.stops if stop.day == repair.clock.day),
        key=lambda stop: stop.start,
    )
    replacements = dict((repair.replacement,)) if repair.replacement else {}
    expected_order = [
        replacements.get(stop.place_id, stop.place_id) for stop in original_today
        if stop.place_id not in repair.removed_place_ids or stop.place_id in replacements
    ]
    if repair.replacement:
        old_id, _ = repair.replacement
        for stop in original_today:
            if stop.place_id != old_id and updated.get(stop.place_id) != stop:
                violations.append(Violation("OTHER_VISIT_CHANGED", stop.place_id, "A replacement must preserve the other visits and their times."))
    if expected_order != [stop.place_id for stop in today]:
        violations.append(Violation("REPAIR_ORDER_CHANGED", None, "The repair must keep the remaining visits in their original order."))

    upcoming = next((stop for stop in today if stop.start > repair.clock.minute), None)
    if upcoming is not None:
        earliest = repair.departure + data.transfer_time(repair.location_id, upcoming.place_id)
        if upcoming.start < earliest:
            name = data.places[upcoming.place_id].name
            available = clock_time(earliest) if earliest < 24 * 60 else "after midnight"
            violations.append(Violation("DELAY_TRANSFER", upcoming.place_id, f"From the current location, the earliest arrival at {name} is {available}."))
    return violations
