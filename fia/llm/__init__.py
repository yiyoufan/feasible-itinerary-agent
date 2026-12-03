import re
from typing import Protocol

from fia.contracts import DelayEvent, RequestError
from fia.llm.duration import duration_minutes


class TextParser(Protocol):
    def wishlist_entries(self, text: str) -> tuple[str, ...]: ...

    def delay_event(self, text: str) -> DelayEvent: ...


_BULLET = re.compile(r"^\s*(?:[-*•]\s+|[0-9]+[.)]\s+)")
_DELAY = re.compile(
    r"(?:(?:(?:we're|we are|i'm|i am)\s+)?(?:running|delayed by)\s+)?"
    r"(?P<duration>.+?)"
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
        minutes = duration_minutes(match["duration"]) if match else None
        if minutes is None:
            raise RequestError('Enter a delay such as "Running 30 minutes late".')
        return DelayEvent(minutes)
