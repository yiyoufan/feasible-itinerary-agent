from datetime import date

from fia.contracts import Interval, Place, Plan, Stop
from fia.data import TripData
from fia.solver import schedule
from fia.verifier import verify_itinerary


def _start_ranges(place: Place, day: date, bounds: Interval, rain: tuple[Interval, ...]) -> list[tuple[int, int]]:
    ranges = []
    for window in place.hours.get(day, ()):
        start, end = max(window.start, bounds.start), min(window.end, bounds.end) - place.duration
        if start <= end:
            ranges.append((start, end))
    if not place.outdoor:
        return ranges
    for rainy in rain:
        allowed = []
        for start, end in ranges:
            before = min(end, rainy.start - place.duration)
            after = max(start, rainy.end)
            if start <= before:
                allowed.append((start, before))
            if after <= end:
                allowed.append((after, end))
        ranges = allowed
    return ranges


def _ortools(data: TripData, places: tuple[Place, ...], required: frozenset[str]) -> Plan | None:
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    day, bounds = next(iter(data.days.items()))
    eligible = {place.id: _start_ranges(place, day, bounds, data.rain[day]) for place in places}
    places = tuple(place for place in places if eligible[place.id])
    ids = [data.origin_id, *[place.id for place in places], data.destination_id]
    durations = [0, *[place.duration for place in places], 0]
    manager = pywrapcp.RoutingIndexManager(len(ids), 1, [0], [len(ids) - 1])
    routing = pywrapcp.RoutingModel(manager)

    def transit(left: int, right: int) -> int:
        origin, destination = manager.IndexToNode(left), manager.IndexToNode(right)
        return durations[origin] + data.transfer_time(ids[origin], ids[destination])

    travel_index = routing.RegisterTransitCallback(transit)
    routing.SetArcCostEvaluatorOfAllVehicles(travel_index)
    routing.AddDimension(travel_index, bounds.end - bounds.start, bounds.end, False, "time")
    timing = routing.GetDimensionOrDie("time")
    timing.CumulVar(routing.Start(0)).SetValue(bounds.start)
    timing.CumulVar(routing.End(0)).SetRange(bounds.start, bounds.end)
    for node, place in enumerate(places, start=1):
        index = manager.NodeToIndex(node)
        ranges = sorted(eligible[place.id])
        variable = timing.CumulVar(index)
        variable.SetRange(ranges[0][0], ranges[-1][1])
        maximum = ranges[0][1]
        for start, end in ranges[1:]:
            if maximum + 1 < start:
                variable.RemoveInterval(maximum + 1, start - 1)
            maximum = max(maximum, end)
        if place.id not in required:
            routing.AddDisjunction([index], max(360, 650 - node * 25))
        routing.AddVariableMinimizedByFinalizer(variable)
    timing.CumulVar(routing.End(0)).SetMax(bounds.end)
    routing.AddVariableMinimizedByFinalizer(timing.CumulVar(routing.End(0)))

    options = pywrapcp.DefaultRoutingSearchParameters()
    options.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PARALLEL_CHEAPEST_INSERTION
    options.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GUIDED_LOCAL_SEARCH
    options.time_limit.FromMilliseconds(750)
    solution = routing.SolveWithParameters(options)
    if solution is None:
        return None

    stops = []
    index = solution.Value(routing.NextVar(routing.Start(0)))
    while not routing.IsEnd(index):
        place = places[manager.IndexToNode(index) - 1]
        start = solution.Value(timing.CumulVar(index))
        stops.append(Stop(place.id, day, start, start + place.duration, place.pinned))
        index = solution.Value(routing.NextVar(index))
    return Plan(tuple(stops))


def optimize_day(data: TripData, places: tuple[Place, ...], required: frozenset[str]) -> tuple[Plan, str]:
    baseline = schedule(places, data, required)
    if len(places) <= 1:
        return baseline, "Greedy"
    try:
        candidate = _ortools(data, places, required)
    except ImportError:
        candidate = None
    if candidate and not verify_itinerary(candidate, data, required) and (
        len(candidate.stops) >= len(baseline.stops) or verify_itinerary(baseline, data, required)
    ):
        return candidate, "OR-Tools"
    return baseline, "Greedy"
