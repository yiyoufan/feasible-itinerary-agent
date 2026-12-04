from collections.abc import Iterable

from fia.contracts import Interval, Place, Plan, Stop
from fia.data import TripData


def schedule(places: Iterable[Place], data: TripData, must_do_ids: frozenset[str]) -> Plan:
    """Insert visits into the earliest available slot, with required visits placed first."""
    by_day = {day: [] for day in sorted(data.days)}
    for place in sorted(places, key=lambda item: item.id not in must_do_ids):
        for day, stops in by_day.items():
            rain = data.rain[day] if place.outdoor else ()
            slot = _find_slot(place, data, data.days[day], place.hours.get(day, ()), rain, stops)
            if slot is not None:
                stops.append(Stop(place.id, day, slot, slot + place.duration, place.pinned))
                stops.sort(key=lambda stop: stop.start)
                break
    return Plan(tuple(stop for stops in by_day.values() for stop in stops))


def _find_slot(
    place: Place,
    data: TripData,
    bounds: Interval,
    hours: tuple[Interval, ...],
    rain: tuple[Interval, ...],
    stops: list[Stop],
) -> int | None:
    previous_id, previous_end = data.origin_id, bounds.start
    for following in (*stops, None):
        next_id = following.place_id if following else data.destination_id
        next_start = following.start if following else bounds.end
        earliest = previous_end + data.transfer_time(previous_id, place.id)
        latest_end = next_start - data.transfer_time(place.id, next_id)
        for window in hours:
            start = max(earliest, window.start)
            for rainy in rain:
                if rainy.overlaps(start, start + place.duration):
                    start = rainy.end
            if start + place.duration <= min(latest_end, window.end):
                return start
        previous_id, previous_end = next_id, following.end if following else bounds.end
    return None
