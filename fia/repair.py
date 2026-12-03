from dataclasses import replace

from fia.contracts import DelayEvent, Plan, RepairContext, RequestError
from fia.data import TripData


def shift_today(plan: Plan, data: TripData, event: DelayEvent) -> tuple[Plan, RepairContext]:
    clock = data.clock
    today = tuple(stop for stop in plan.stops if stop.day == clock.day)
    started = tuple(stop for stop in today if stop.start <= clock.minute)
    remaining = tuple(stop for stop in today if stop.start > clock.minute)
    if not remaining:
        raise RequestError("There are no remaining visits on the demo day.")

    last = max(started, key=lambda stop: stop.start, default=None)
    location_id = last.place_id if last else data.origin_id
    ready_at = max(clock.minute, last.end) if last else clock.minute
    context = RepairContext(plan, clock, location_id, ready_at + event.minutes)

    first = min(remaining, key=lambda stop: stop.start)
    earliest = context.departure + data.transfer_time(context.location_id, first.place_id)
    shift = max(event.minutes, earliest - first.start)
    shifted = Plan(tuple(
        replace(stop, start=stop.start + shift, end=stop.end + shift)
        if stop in remaining and not stop.pinned else stop
        for stop in plan.stops
    ))
    return shifted, context
