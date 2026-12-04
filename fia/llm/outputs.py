import re

from fia.contracts import ClosureEvent, DelayConfirmationRequired, DelayEvent, RequestError
from fia.llm.duration import grounded_duration_minutes


_DELAY_QUESTIONS = {
    "missing_duration": "How many minutes late are you running?",
    "ambiguous_duration": "Which delay should I use? Enter a single duration.",
    "unsupported_event": "This demo repairs delays. How late are you running?",
}
_URL_CONTINUATION = frozenset("/?&=%+#_~:@-$")


def wishlist_entries(reply: object, text: str) -> tuple[str, ...]:
    if not isinstance(reply, dict) or set(reply) != {"entries"} or not isinstance(reply["entries"], list):
        raise RequestError("The wishlist parser returned an invalid response.")

    cursor = 0
    entries = []
    for entry in reply["entries"]:
        if not isinstance(entry, str) or not entry or entry != entry.strip():
            raise RequestError("The wishlist parser returned an invalid place name or link.")
        start = text.find(entry, cursor)
        if start < 0:
            raise RequestError("The wishlist parser returned entries outside the pasted text or out of order.")
        cursor = start + len(entry)
        if entry.startswith(("https://", "http://")) and cursor < len(text):
            following = text[cursor]
            if following.isalnum() or following in _URL_CONTINUATION:
                raise RequestError("The wishlist parser cut off a link. Enter the full link on its own line.")
        entries.append(entry)
    return tuple(entries)


def delay_event(reply: object, text: str) -> DelayEvent:
    if not isinstance(reply, dict):
        raise RequestError("The delay parser returned an invalid response.")

    fields = set(reply)
    if fields == {"reason"}:
        reason = reply["reason"]
        if isinstance(reason, str) and reason in _DELAY_QUESTIONS:
            raise RequestError(_DELAY_QUESTIONS[reason])
        raise RequestError("The delay parser returned an invalid response.")

    if fields not in ({"minutes", "evidence"}, {"minutes", "evidence", "confirmation"}):
        raise RequestError("The delay parser returned an invalid response.")
    if "confirmation" in reply and reply["confirmation"] != "delay_only":
        raise RequestError("The delay parser returned an invalid confirmation request.")

    event = DelayEvent(reply["minutes"])
    phrase = reply["evidence"]
    if not isinstance(phrase, str) or not phrase or phrase != phrase.strip():
        raise RequestError("Enter the delay as one duration, such as 30 minutes.")
    if grounded_duration_minutes(text, phrase) != event.minutes:
        raise RequestError("I couldn't verify the delay from your message. How many minutes late are you running?")
    if "confirmation" in reply:
        raise DelayConfirmationRequired(event)
    return event


def repair_event(reply: object, text: str) -> DelayEvent | ClosureEvent:
    if not isinstance(reply, dict):
        raise RequestError("The repair parser returned an invalid response.")
    kind = reply.get("type")
    if kind == "delay":
        return delay_event({key: value for key, value in reply.items() if key != "type"}, text)
    if reply == {"type": "closure", "reason": "missing_place"}:
        raise RequestError("Which scheduled stop is closed?")
    if reply == {"type": "clarify", "reason": "multiple_events"}:
        raise RequestError("Preview one change at a time. Which delay or closed stop should I handle first?")
    if reply == {"type": "unsupported"}:
        raise RequestError("Live repairs handle delays and reported closures. Enter a delay or name the closed stop.")
    if kind == "closure" and set(reply) == {"type", "place", "evidence"}:
        place, evidence = reply["place"], reply["evidence"]
        if (
            isinstance(place, str) and 0 < len(place.strip()) <= 140 and place.strip().casefold() in text.casefold()
            and isinstance(evidence, str) and evidence.strip().casefold() in text.casefold()
            and re.search(r"\b(?:closed|closure|shut(?:\s+down)?|cerrad[oa])\b", evidence, re.I)
        ):
            return ClosureEvent(place.strip())
        raise RequestError("Name the scheduled stop and say that it is closed.")
    raise RequestError("The repair parser returned an invalid response.")
