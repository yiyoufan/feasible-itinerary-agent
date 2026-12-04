from dataclasses import replace

from fia.contracts import DelayEvent, Plan, RepairContext, RequestError, Stop
from fia.data import TripData


def _repair_position(today: tuple[Stop, ...], data: TripData) -> tuple[str, int]:
    minute = data.clock.minute
    last = max((stop for stop in today if stop.start <= minute), key=lambda stop: stop.start, default=None)
    if last is None:
        return data.origin_id, minute
    return last.place_id, max(minute, last.end)


def shift_today(plan: Plan, data: TripData, event: DelayEvent) -> tuple[Plan, RepairContext]:
    clock = data.clock
    today = tuple(stop for stop in plan.stops if stop.day == clock.day)
    remaining = tuple(stop for stop in today if stop.start > clock.minute)
    if not remaining:
        raise RequestError("There are no remaining visits on the selected day.")

    location_id, ready_at = _repair_position(today, data)
    context = RepairContext(plan, clock, location_id, ready_at + event.minutes)

    first = min(remaining, key=lambda stop: stop.start)
    earliest = data.earliest_arrival(clock.day, context.departure, data.transfer_time(context.location_id, first.place_id))
    shift = max(event.minutes, earliest - first.start)
    shifted = Plan(tuple(
        replace(stop, start=stop.start + shift, end=stop.end + shift)
        if stop in remaining and not stop.pinned else stop
        for stop in plan.stops
    ))
    return shifted, context


def remove_closed_visit(plan: Plan, data: TripData, place_id: str) -> tuple[Plan, RepairContext]:
    clock = data.clock
    today = tuple(stop for stop in plan.stops if stop.day == clock.day)
    target = next((stop for stop in today if stop.place_id == place_id), None)
    if target is None:
        raise RequestError("The reported closure must refer to a visit on the selected day.")
    name = data.places[place_id].name
    if target.start <= clock.minute:
        raise RequestError(f"The visit to {name} has already started. Only upcoming visits can be removed.")
    if target.pinned:
        raise RequestError(f"{name} has a fixed booking. Review the booking before changing this stop.")

    location_id, ready_at = _repair_position(today, data)
    context = RepairContext(plan, clock, location_id, ready_at, frozenset({place_id}))
    return Plan(tuple(stop for stop in plan.stops if stop != target)), context
