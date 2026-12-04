import calendar
import json
import re
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from fia.contracts import RequestError
from fia.llm.parley import ParleySettings, ParleyTransport, chat_completion


_PROMPT = Path(__file__).resolve().parents[1] / "llm" / "prompts" / "trip.md"
_DAY = timedelta(days=1)
_MAX_ACTIVITY_DAYS = 7
_NAMED_BREAK = re.compile(r"\b(?:(?:spring|winter|summer|fall|autumn|school|easter)\s+break|reading\s+week)\b", re.I)
_BREAK_QUESTION = "What are your break travel dates? Add both your arrival and departure dates to the trip request."
_MONTH_WORD = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
_DAY_NUMBER = r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\b"
_DATE_TEXT = re.compile(rf"\b(?:\d{{4}}[-/]\d{{1,2}}[-/]\d{{1,2}}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?|"
                        rf"{_MONTH_WORD}\s+{_DAY_NUMBER}|{_DAY_NUMBER}\s+(?:of\s+)?{_MONTH_WORD}(?!\w))", re.I)
_RANGE_JOINER = r"(?:[-–—]|\bto\b|\bthrough\b|\buntil\b)"
_DURATION_TEXT = re.compile(r"\b(?:\d+|a|an|one|two|three|four|five|six|seven)\s*[- ]\s*(?:(?:full|activity|sightseeing)\s+)?(?:days?|weeks?)\b", re.I)


@dataclass(frozen=True)
class TripRequest:
    city: str
    country_code: str = ""
    origin: str | None = None
    month: str | None = None
    arrival_date: date | None = None
    departure_date: date | None = None
    arrival_weekdays: tuple[int, ...] = ()
    departure_weekday: int | None = None
    departure_time: int | None = None
    activity_days: int = 2
    nature_day: bool = False
    rental_car: bool = False
    hotel_near_transit: bool = False
    airport_car_return: bool = False
    hotel_nightly_usd: float | None = None
    rental_total_usd: float | None = None
    must_do: tuple[str, ...] = ()
    interests: tuple[str, ...] = ()


@dataclass(frozen=True)
class TripDates:
    arrival: date
    departure: date
    activity_days: tuple[date, ...]
    alternatives: tuple[tuple[date, date], ...]


def _string(value: object, limit: int) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _date(value: object) -> date | None:
    if value is None:
        return None
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        raise RequestError("Give the trip dates or a month and year.")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise RequestError("One of the trip dates is invalid.") from error


def _weekday(value: object) -> bool:
    return type(value) is int and 0 <= value <= 6


def _budget(value: object, amounts: set[float]) -> float | None:
    return float(value) if type(value) in (float, int) and 0 < value < 100_000 and value in amounts else None


_DOLLARS = re.compile(r"(?:\$\s*|\bUSD\s+)([0-9][\d,]*(?:\.\d+)?)|\b([0-9][\d,]*(?:\.\d+)?)\s*(?:\$|USD\b|dollars?\b)", re.I)


def _quoted_time(value: str, text: str) -> int | None:
    clock = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", value)
    if not clock:
        return None
    hour, minute = int(clock[1]), int(clock[2])
    clock24 = rf"(?<!\d)0?{hour}:{minute:02d}(?!\d)"
    clock12 = rf"\b{hour % 12 or 12}" + (rf":{minute:02d}" if minute else r"(?::00)?") + (r"\s*p\.?m\.?" if hour >= 12 else r"\s*a\.?m\.?")
    return hour * 60 + minute if re.search(rf"{clock24}|{clock12}", text, re.I) else None


def _list(value: object, limit: int) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(dict.fromkeys(item.strip() for item in value[:limit] if isinstance(item, str) and 0 < len(item.strip()) <= 100))


def _has_date_range(text: str) -> bool:
    dates = list(_DATE_TEXT.finditer(text))
    if len(dates) >= 2:
        return True
    if not dates:
        return False
    match = dates[0]
    return bool(
        re.match(rf"\s*{_RANGE_JOINER}\s*{_DAY_NUMBER}", text[match.end():], re.I)
        or re.search(rf"\b{_DAY_NUMBER}\s*{_RANGE_JOINER}\s*$", text[:match.start()], re.I)
    )


def decode_brief(value: object, text: str) -> TripRequest:
    if not isinstance(value, dict):
        raise RequestError("I couldn't read the trip request. Try including your destination and travel dates.")
    city = _string(value.get("city"), 100)
    if not city:
        raise RequestError("Which city would you like to visit?")
    country = _string(value.get("country_code"), 8).upper()
    month = _string(value.get("month"), 7)
    if month:
        _date(f"{month}-01")
    origin = _string(value.get("origin"), 100) or None
    arrival, departure = _date(value.get("arrival_date")), _date(value.get("departure_date"))
    named_break = _NAMED_BREAK.search(text) is not None
    if named_break and (arrival is None or departure is None or not _has_date_range(text)):
        raise RequestError(_BREAK_QUESTION)
    weekdays = value.get("arrival_weekdays")
    arrivals = tuple(dict.fromkeys(day for day in weekdays if _weekday(day))) if isinstance(weekdays, list) else ()
    departure_weekday = value.get("departure_weekday")
    departure_time = _string(value.get("departure_time"), 5)
    amounts = {float((match[1] or match[2]).replace(",", "")) for match in _DOLLARS.finditer(text)}
    days = value.get("activity_days")
    if arrival is not None and departure is not None and (days is None or (named_break and not _DURATION_TEXT.search(text))):
        days = (departure - arrival).days + (-1 if origin else 1)
    if type(days) is int and not 1 <= days <= _MAX_ACTIVITY_DAYS:
        raise RequestError("Choose between one and seven activity days for this trip.")
    must_do = tuple(item for item in _list(value.get("must_do"), 8) if item.casefold() in text.casefold())
    return TripRequest(
        city=city,
        country_code=country if re.fullmatch(r"[A-Z]{2}", country) else "",
        origin=origin,
        month=month or None,
        arrival_date=arrival,
        departure_date=departure,
        arrival_weekdays=arrivals,
        departure_weekday=departure_weekday if _weekday(departure_weekday) else None,
        departure_time=_quoted_time(departure_time, text),
        activity_days=days if type(days) is int else 2,
        nature_day=value.get("nature_day") is True,
        rental_car=value.get("rental_car") is True,
        hotel_near_transit=value.get("hotel_near_transit") is True,
        airport_car_return=value.get("airport_car_return") is True,
        hotel_nightly_usd=_budget(value.get("hotel_nightly_usd"), amounts),
        rental_total_usd=_budget(value.get("rental_total_usd"), amounts),
        must_do=must_do,
        interests=_list(value.get("interests"), 5),
    )


def interpret_trip(
    text: str, settings: ParleySettings, today: date, transport: ParleyTransport = chat_completion
) -> TripRequest:
    if not 0 < len(text.strip()) <= 4_000:
        raise RequestError("Describe your trip in 4,000 characters or fewer.")
    if _NAMED_BREAK.search(text) and not _has_date_range(text):
        raise RequestError(_BREAK_QUESTION)
    payload = json.dumps({"text": text.strip(), "today": today.isoformat()}, ensure_ascii=False)
    try:
        result = transport(settings, _PROMPT.read_text(encoding="utf-8"), payload)
    except RequestError:
        raise
    except (OSError, ValueError) as error:
        raise RequestError("Parley could not read the trip brief. Try again.") from error
    return decode_brief(result, text)


def select_dates(request: TripRequest, today: date) -> TripDates:
    flight = bool(request.origin)
    minimum_span = request.activity_days + (1 if flight else -1)
    if request.arrival_date:
        starts = [request.arrival_date]
    elif request.month:
        year, month = map(int, request.month.split("-"))
        starts = [date(year, month, day) for day in range(1, calendar.monthrange(year, month)[1] + 1)]
    elif request.departure_date:
        starts = [request.departure_date - timedelta(days=minimum_span)]
    else:
        starts = [today + timedelta(days=offset) for offset in range(1, 15)]

    options = []
    for start in starts:
        if start < today or (request.arrival_weekdays and start.weekday() not in request.arrival_weekdays):
            continue
        earliest_end = start + timedelta(days=minimum_span)
        if request.departure_date:
            end = request.departure_date
        elif request.departure_weekday is not None:
            # A travel weekend must use the next specified return weekday, even when it is too short.
            end = start + timedelta(days=(request.departure_weekday - start.weekday()) % 7)
        else:
            end = earliest_end
        if end < earliest_end or (end - start).days > _MAX_ACTIVITY_DAYS + 1:
            continue
        if request.departure_weekday is not None and end.weekday() != request.departure_weekday:
            continue
        options.append((start, end))

    if not options:
        raise RequestError("The arrival and return constraints leave too few full activity days. Try an earlier arrival or a later return.")
    start, end = options[0]
    first_activity = start + _DAY if flight else start
    days = tuple(first_activity + timedelta(days=offset) for offset in range(request.activity_days))
    return TripDates(start, end, days, tuple(options[1:4]))
