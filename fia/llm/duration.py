import re


_ONES = {
    word: value
    for value, word in enumerate((
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine",
        "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen",
        "eighteen", "nineteen",
    ))
}
_TENS = {
    word: value * 10
    for value, word in enumerate(("twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"), 2)
}
_FRACTIONS = {
    "half an hour": 30,
    "half hour": 30,
    "a half hour": 30,
    "an hour and a half": 90,
    "one hour and a half": 90,
    "1 hour and a half": 90,
    "a quarter of an hour": 15,
    "a quarter hour": 15,
    "three quarters of an hour": 45,
}
_SMALL_WORDS = "|".join(_ONES)
_UNIT_WORDS = "|".join(word for word, value in _ONES.items() if 0 < value < 10)
_TENS_WORDS = "|".join(_TENS)
_NUMBER = rf"(?:[0-9]{{1,4}}|(?:{_TENS_WORDS})(?:[- ](?:{_UNIT_WORDS}))?|{_SMALL_WORDS}|an?)"
_UNIT_GAP = r"\s*(?:[-‑]\s*)?"
_HOUR_UNIT = r"(?:hours?|hrs?|h)"
_MINUTE_UNIT = r"(?:minutes?|mins?|m)"
_MINUTE_PHRASE = rf"{_NUMBER}{_UNIT_GAP}{_MINUTE_UNIT}"
_DURATION = re.compile(
    rf"(?:(?P<hours>{_NUMBER}){_UNIT_GAP}{_HOUR_UNIT}\s*(?:and\s+)?)?"
    rf"(?:(?P<minutes>{_NUMBER}){_UNIT_GAP}{_MINUTE_UNIT})?"
)
_FRACTION_PHRASES = "|".join(re.escape(phrase).replace(r"\ ", r"\s+") for phrase in _FRACTIONS)
_DURATIONS_IN_TEXT = re.compile(
    rf"(?<![\w+.\-−])(?<![0-9][–—])(?:(?:about|around|roughly)\s+)?"
    rf"(?:{_FRACTION_PHRASES}|{_NUMBER}{_UNIT_GAP}{_HOUR_UNIT}"
    rf"(?:\s*(?:and\s+)?{_MINUTE_PHRASE})?|{_MINUTE_PHRASE})(?!\w)",
    re.IGNORECASE,
)


def _number(phrase: str | None) -> int | None:
    if phrase is None:
        return 0
    if phrase.isdecimal():
        return int(phrase)
    if phrase in {"a", "an"}:
        return 1

    first, _, second = phrase.replace("-", " ").partition(" ")
    if second:
        tens, ones = _TENS.get(first), _ONES.get(second)
        return tens + ones if tens is not None and ones is not None and 0 < ones < 10 else None
    return _ONES.get(first, _TENS.get(first))


def duration_minutes(phrase: str) -> int | None:
    """Interpret a standalone duration phrase using the supported hour and minute forms."""
    text = " ".join(phrase.casefold().split())
    text = re.sub(r"^(?:about|around|roughly) ", "", text)
    if text in _FRACTIONS:
        return _FRACTIONS[text]

    match = _DURATION.fullmatch(text)
    if match is None or not any(match.groupdict().values()):
        return None
    hours, minutes = _number(match["hours"]), _number(match["minutes"])
    if hours is None or minutes is None:
        return None
    return 60 * hours + minutes


def grounded_duration_minutes(text: str, evidence: str) -> int | None:
    """Check that the quoted duration occurs in the source with the same value."""
    quoted = duration_minutes(evidence)
    if quoted is None:
        return None
    for match in _DURATIONS_IN_TEXT.finditer(text):
        complete = match.group()
        if evidence in complete and duration_minutes(complete) == quoted:
            return quoted
    return None
