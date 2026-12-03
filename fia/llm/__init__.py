import re
from typing import Protocol

from fia.contracts import DelayEvent, RequestError


class TextParser(Protocol):
    def wishlist_entries(self, text: str) -> tuple[str, ...]: ...

    def delay_event(self, text: str) -> DelayEvent: ...


_BULLET = re.compile(r"^\s*(?:[-*•]\s+|[0-9]+[.)]\s+)")
_DELAY = re.compile(
    r"(?:(?:(?:we're|we are|i'm|i am)\s+)?(?:running|delayed by)\s+)?"
    r"(?:(?P<hours>[0-9]{1,2})\s*(?:hours?|hrs?|h)\s*(?:and\s+)?)?"
    r"(?:(?P<minutes>[0-9]{1,3})\s*(?:minutes?|mins?|m))?"
    r"(?:\s+(?:late|behind))?[.!]?",
    re.IGNORECASE,
)


class FixtureParser:
    """Parse the demo's input formats with no network or account configuration."""

    def wishlist_entries(self, text: str) -> tuple[str, ...]:
        entries = (_BULLET.sub("", line).strip() for line in text.splitlines())
        return tuple(entry for entry in entries if entry)

    def delay_event(self, text: str) -> DelayEvent:
        match = _DELAY.fullmatch(text.strip().replace("’", "'"))
        if match is None or not any(match.groupdict().values()):
            raise RequestError('Enter a delay such as "Running 30 minutes late".')
        minutes = 60 * int(match["hours"] or 0) + int(match["minutes"] or 0)
        return DelayEvent(minutes)
