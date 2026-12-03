from dataclasses import dataclass
from datetime import date


def clock_time(minutes: int) -> str:
    hours, minutes = divmod(minutes, 60)
    return f"{hours:02d}:{minutes:02d}"


@dataclass(frozen=True)
class Interval:
    start: int
    end: int

    def contains(self, start: int, end: int) -> bool:
        return self.start <= start <= end <= self.end

    def overlaps(self, start: int, end: int) -> bool:
        return start < self.end and self.start < end


@dataclass(frozen=True)
class Place:
    id: str
    name: str
    area: str
    duration: int
    hours: dict[date, tuple[Interval, ...]]
    aliases: tuple[str, ...]
    outdoor: bool = False
    permanently_closed: bool = False
    pinned: bool = False


@dataclass(frozen=True)
class Stop:
    place_id: str
    day: date
    start: int
    end: int
    pinned: bool = False


@dataclass(frozen=True)
class Plan:
    stops: tuple[Stop, ...]


@dataclass(frozen=True)
class DemoClock:
    day: date
    minute: int


@dataclass(frozen=True)
class DelayEvent:
    minutes: int


@dataclass(frozen=True)
class RepairContext:
    previous: Plan
    clock: DemoClock
    location_id: str
    departure: int


@dataclass(frozen=True)
class Violation:
    code: str
    place_id: str | None
    message: str


@dataclass(frozen=True)
class Notice:
    code: str
    entry: str
    message: str


@dataclass(frozen=True)
class Change:
    before: Stop
    after: Stop


@dataclass(frozen=True)
class VerifiedPlan:
    plan: Plan
    must_do_ids: frozenset[str]
    notices: tuple[Notice, ...] = ()
    changes: tuple[Change, ...] = ()


class RequestError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        notices: tuple[Notice, ...] = (),
        violations: tuple[Violation, ...] = (),
    ) -> None:
        super().__init__(message)
        self.notices = notices
        self.violations = violations


class ClarificationRequired(RequestError):
    def __init__(self, entry: str, candidates: tuple[Place, ...]) -> None:
        super().__init__(f'Which place did you mean by "{entry}"?')
        self.entry = entry
        self.candidates = candidates
