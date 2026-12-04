import json
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from fia.contracts import DemoClock, Interval, Place


TRANSFER_BUFFER_MINUTES = 10
LISBON_FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "lisbon" / "trip.json"


@dataclass(frozen=True)
class TripData:
    city: str
    timezone: str
    days: dict[date, Interval]
    places: dict[str, Place]
    origin_id: str
    travel: dict[str, dict[str, int]]
    rain: dict[date, tuple[Interval, ...]]
    clock: DemoClock
    sample_wishlist: str
    sample_must_do: str
    sample_delay: str
    end_id: str | None = None
    breaks: dict[date, tuple[Interval, ...]] = field(default_factory=dict)

    @property
    def destination_id(self) -> str:
        return self.end_id or self.origin_id

    def transfer_time(self, origin: str, destination: str) -> int:
        return self.travel[origin][destination] + TRANSFER_BUFFER_MINUTES

    def earliest_arrival(self, day: date, start: int, duration: int) -> int:
        for pause in self.breaks.get(day, ()):
            if pause.overlaps(start, start + duration):
                start = pause.end
        return start + duration

    def latest_departure(self, day: date, end: int, duration: int) -> int:
        for pause in reversed(self.breaks.get(day, ())):
            if pause.overlaps(end - duration, end):
                end = pause.start
        return end - duration


def _minute(time: str) -> int:
    hours, minutes = map(int, time.split(":"))
    return hours * 60 + minutes


def _interval(times: list[str]) -> Interval:
    start, end = map(_minute, times)
    return Interval(start, end)


def _intervals_by_day(values: dict[str, list[list[str]]]) -> dict[date, tuple[Interval, ...]]:
    return {
        date.fromisoformat(day): tuple(sorted(map(_interval, intervals), key=lambda item: item.start))
        for day, intervals in values.items()
    }


def load_lisbon() -> TripData:
    fixture = json.loads(LISBON_FIXTURE.read_text(encoding="utf-8"))
    places = {}
    for item in fixture["places"]:
        place = Place(
            id=item["id"],
            name=item["name"],
            area=item["area"],
            duration=item["duration"],
            hours=_intervals_by_day(item["hours"]),
            aliases=tuple(item.get("aliases", ())),
            outdoor=item.get("outdoor", False),
            permanently_closed=item.get("permanently_closed", False),
            pinned=item.get("pinned", False),
        )
        places[place.id] = place

    matrix = fixture["travel"]
    travel = {
        origin: dict(zip(matrix["ids"], row, strict=True))
        for origin, row in zip(matrix["ids"], matrix["minutes"], strict=True)
    }
    clock = fixture["clock"]
    sample = fixture["sample"]
    return TripData(
        city=fixture["city"],
        timezone=fixture["timezone"],
        days={date.fromisoformat(day): _interval(bounds) for day, bounds in fixture["days"].items()},
        places=places,
        origin_id=fixture["origin_id"],
        travel=travel,
        rain=_intervals_by_day(fixture["rain"]),
        clock=DemoClock(date.fromisoformat(clock["day"]), _minute(clock["time"])),
        sample_wishlist="\n".join(sample["wishlist"]),
        sample_must_do=sample["must_do"],
        sample_delay=sample["delay"],
    )
