import math
from dataclasses import dataclass
from urllib.parse import urlencode

from fia.live.research import MetroLine, Source, distance_km


Point = tuple[float, float]
Matrix = dict[str, dict[str, int]]
_UNREACHABLE = 24 * 60


@dataclass(frozen=True)
class Journey:
    mode: str
    minutes: int
    kilometers: float
    distance_kind: str
    source: Source | None = None
    detail: str | None = None


@dataclass(frozen=True)
class JourneyMatrix:
    journeys: dict[str, dict[str, Journey]]
    source: Source | None

    def for_points(self, ids: tuple[str, ...]) -> dict[str, dict[str, Journey]]:
        return {key: {other: self.journeys[key][other] for other in ids} for key in ids}


def directions(start: Point, end: Point, mode: str) -> str:
    return "https://www.google.com/maps/dir/?" + urlencode({
        "api": 1, "origin": f"{start[0]},{start[1]}", "destination": f"{end[0]},{end[1]}", "travelmode": mode,
    })


def _metro_connections(points: dict[str, Point], lines: tuple[MetroLine, ...]) -> dict[tuple[str, str], Journey]:
    connections = {}
    for line in lines:
        cumulative = [0.0]
        for (_, first), (_, second) in zip(line.stops, line.stops[1:]):
            cumulative.append(cumulative[-1] + distance_km(first, second))
        nearby = {}
        for key, point in points.items():
            walk, index = min((distance_km(point, stop), i) for i, (_, stop) in enumerate(line.stops))
            if walk <= 0.65:
                nearby[key] = walk, index
        for origin, (first_walk, board) in nearby.items():
            for destination, (last_walk, exit_stop) in nearby.items():
                if board >= exit_stop:
                    continue
                rail = cumulative[exit_stop] - cumulative[board]
                if rail < 0.5:
                    continue
                walking = (first_walk + last_walk) * 1.25
                minutes = math.ceil(walking * 15 + rail * 2.3) + 10
                detail = f"Line {line.name} from {line.stops[board][0]} to {line.stops[exit_stop][0]}. Planning time includes walks and a wait. Check service for your departure."
                key = origin, destination
                existing = connections.get(key)
                if existing is None or minutes < existing.minutes:
                    connections[key] = Journey("Metro", minutes, walking + rail, "estimated", line.source, detail)
    return connections


def choose_journeys(
    points: dict[str, Point], walking: tuple[Matrix, Source | None], driving: tuple[Matrix, Source | None],
    metro: tuple[MetroLine, ...], *, rental: bool = False,
) -> JourneyMatrix:
    walk_minutes, walk_source = walking
    road_minutes, road_source = driving
    rail = _metro_connections(points, metro) if metro and not rental else {}
    journeys = {}
    for origin, start in points.items():
        journeys[origin] = {}
        for destination, end in points.items():
            if origin == destination:
                journeys[origin][destination] = Journey("Walk", 0, 0, "route")
                continue
            direct = distance_km(start, end)
            walk_distance = getattr(walk_minutes, "kilometers", {}).get(origin, {}).get(destination)
            road_distance = getattr(road_minutes, "kilometers", {}).get(origin, {}).get(destination)
            walk_time = walk_minutes[origin][destination]
            road_time = road_minutes[origin][destination]
            walk = Journey("Walk", walk_time, direct if walk_distance is None else walk_distance,
                           "straight-line" if walk_distance is None else "route", walk_source)
            car = Journey("Rental car" if rental else "Taxi / rideshare", road_time + (0 if rental else 8),
                          direct if road_distance is None else road_distance, "straight-line" if road_distance is None else "route", road_source,
                          None if rental else "Includes a pickup allowance. Check taxi or Uber availability and traffic.")
            train = rail.get((origin, destination))
            if rental:
                chosen = car
            elif walk.minutes <= 22 and walk.kilometers <= 1.6:
                chosen = walk
            elif train and train.minutes <= min(walk.minutes, car.minutes + 12):
                chosen = train
            else:
                chosen = car if road_time < _UNREACHABLE and (direct >= 1.4 or car.minutes < walk.minutes) else walk
            journeys[origin][destination] = chosen
    return JourneyMatrix(journeys, road_source if rental else walk_source or road_source)
