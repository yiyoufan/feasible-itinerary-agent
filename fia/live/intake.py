import calendar
import json
import re
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from fia.contracts import RequestError
from fia.llm.parley import ParleySettings, ParleyTransport, chat_completion


_PROMPT = Path(__file__).resolve().parents[1] / "llm" / "prompts" / "trip.md"
_DAY = timedelta(days=1)
_MESSAGE_LIMIT = 4_000
MAX_TRIP_DAYS = 14
TRIP_LIMIT_MESSAGE = f"The planner supports up to {MAX_TRIP_DAYS} calendar days, including travel days. Try a shorter trip."
_NAMED_BREAK = re.compile(r"\b(?:(?:spring|winter|summer|fall|autumn|school|easter)\s+break|reading\s+week)\b", re.I)
_MONTH_WORD = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
_DAY_NUMBER = r"(?:0?[1-9]|[12]\d|3[01])(?:st|nd|rd|th)?\b"
_DATE_TEXT = re.compile(rf"\b(?:\d{{4}}[-/]\d{{1,2}}[-/]\d{{1,2}}|\d{{1,2}}[/-]\d{{1,2}}(?:[/-]\d{{2,4}})?|"
                        rf"{_MONTH_WORD}\s+{_DAY_NUMBER}|{_DAY_NUMBER}\s+(?:of\s+)?{_MONTH_WORD}(?!\w))", re.I)
_NUMBER_WORDS = {word: number for number, word in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen twenty".split()
)} | {"a": 1, "an": 1}
_DURATION = rf"(?P<count>\d+|{'|'.join(_NUMBER_WORDS)})[\s\-–‑]+(?P<kind>(?:(?:full|activity|sightseeing)[ -]+)+)?(?P<unit>days?|weeks?|nights?)\b"
_DURATION_TEXT = re.compile(rf"\b{_DURATION}", re.I)
_MONTH_DURATION = re.compile(rf"\b(?P<month>{_MONTH_WORD})(?:\s+(?P<year>\d{{4}}))?\s+{_DURATION}", re.I)
_TRIP_LENGTH = re.compile(r"^\s*(?:(?:long|total)\s+)?(?:trip|vacation|holiday|break|stay|in total)\b", re.I)
_TRIP_LENGTH_REVISION = re.compile(r"\b(?:make it|make the trip|change it to|change the trip to)\s+$", re.I)
_ACTIVITY_LENGTH = re.compile(r"^\s*(?:of|for)\s+(?:sightseeing|activities)\b", re.I)
_LOCAL_REQUEST = re.compile(r"\b(?:already\s+(?:in|at)|live\s+in|local(?:[- ]only| itinerary)|"
                            r"destination[- ]only|no\s+flights?|skip\s+(?:the\s+)?flights?|activities\s+only)\b", re.I)
_MONTH_NUMBERS = {name[:3].casefold(): number for number, name in enumerate(calendar.month_name) if name}
_OCCUPANCY = re.compile(
    rf"\b(?P<count>[0-9]+|{'|'.join(_NUMBER_WORDS)})[\s-]+"
    r"(?P<unit>adults?|(?:hotel\s+|guest\s+|double\s+|single\s+)?rooms?)\b", re.I,
)


class TripClarification(RequestError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


@dataclass(frozen=True)
class RoutePlace:
    name: str
    country_code: str = ""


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
    trip_days: int | None = None
    local_only: bool = False
    cities: tuple[RoutePlace, ...] = ()
    countries: tuple[RoutePlace, ...] = ()
    return_city: RoutePlace | None = None
    return_to_first_city: bool = False
    intercity_mode: str | None = None
    requested_activity_days: int | None = None
    hotel_adults: int = 1
    hotel_rooms: int = 1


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


def _duration_days(match: re.Match[str]) -> int:
    count = match["count"].casefold()
    # Only comparisons against the supported limits matter for very large counts.
    amount = int(count.lstrip("0")[:5] or "0") if count.isdecimal() else _NUMBER_WORDS[count]
    unit = match["unit"].casefold()
    return amount * (7 if unit.startswith("week") else 1) + unit.startswith("night")


def _name_key(value: str) -> str:
    return "".join(char for char in unicodedata.normalize("NFD", value.casefold()) if not unicodedata.combining(char))


def _country_code(value: object) -> str:
    code = _string(value, 8).upper()
    return code if re.fullmatch(r"[A-Z]{2}", code) else ""


def _route_place(value: object, text: str) -> RoutePlace:
    if isinstance(value, dict):
        name = _string(value.get("name"), 100)
        evidence = _string(value.get("evidence"), 150) or name
        if name and re.search(rf"(?<!\w){re.escape(_name_key(evidence))}(?!\w)", _name_key(text)):
            return RoutePlace(name, _country_code(value.get("country_code")))
    raise TripClarification("destination", "Which cities or countries should be included in the route? List them in the order you want to visit.")


def _route_places(value: object, text: str) -> tuple[RoutePlace, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or len(value) > MAX_TRIP_DAYS:
        raise TripClarification("destination", "Which cities or countries should be included in this trip?")
    places = tuple(_route_place(item, text) for item in value)
    return tuple(place for index, place in enumerate(places) if index == 0 or places[index - 1] != place)


def _lengths(value: dict, text: str) -> tuple[int | None, int | None]:
    durations = list(_DURATION_TEXT.finditer(text))
    trip_lengths, activity_lengths, other_lengths = [], [], []
    for match in durations:
        amount = _duration_days(match)
        trailing = text[match.end():]
        if _TRIP_LENGTH.match(trailing) or (not match["kind"] and _TRIP_LENGTH_REVISION.search(text[:match.start()])):
            trip_lengths.append(amount)
        elif match["kind"] or _ACTIVITY_LENGTH.match(trailing):
            activity_lengths.append(amount)
        else:
            other_lengths.append(amount)
    trip_days = value.get("trip_days")
    if trip_lengths:
        trip_days = trip_lengths[-1]
    elif type(trip_days) is not int or trip_days not in other_lengths:
        loose_length = _MONTH_DURATION.search(text)
        trip_days = _duration_days(loose_length) if loose_length and not loose_length["kind"] else None
    activity_days = activity_lengths[-1] if activity_lengths else value.get("activity_days")
    if not activity_lengths and (trip_days is not None or not durations):
        activity_days = None
    return trip_days, activity_days if type(activity_days) is int else None


def decode_brief(value: object, text: str, today: date | None = None) -> TripRequest:
    if not isinstance(value, dict):
        raise RequestError("I couldn't read the trip request. Try including your destination and trip length.")
    cities = _route_places(value.get("cities"), text)
    countries = tuple(dict.fromkeys(_route_places(value.get("countries"), text)))
    primary = next(iter(cities or countries), RoutePlace(_string(value.get("city"), 100), _country_code(value.get("country_code"))))
    if not primary.name:
        raise TripClarification("destination", "Which city or country would you like to visit?")
    month = _string(value.get("month"), 7)
    arrival, departure = _date(value.get("arrival_date")), _date(value.get("departure_date"))
    reference = today or date.today()
    month_with_duration = _MONTH_DURATION.search(text)
    if month_with_duration:
        # “March 10 days” supplies a month and a duration, not March 10 as an arrival date.
        if not _DATE_TEXT.search(_DURATION_TEXT.sub(" ", text)):
            arrival = departure = None
        number = _MONTH_NUMBERS[month_with_duration["month"][:3].casefold()]
        year = int(month_with_duration["year"]) if month_with_duration["year"] else reference.year + (number < reference.month)
        month = f"{year:04d}-{number:02d}"
    if not (month or arrival or departure) and re.search(r"\bspring\s+break\b", text, re.I):
        month = f"{reference.year + (reference.month > 3):04d}-03"
    if month:
        _date(f"{month}-01")
    origin = _string(value.get("origin"), 100)
    origin_key = _name_key(origin)
    if origin and (origin_key == _name_key(primary.name) or not re.search(rf"(?<!\w){re.escape(origin_key)}(?!\w)", _name_key(text))):
        origin = ""
    local_evidence = _string(value.get("local_only_evidence"), 200)
    local_only = bool(local_evidence and local_evidence.casefold() in text.casefold() and _LOCAL_REQUEST.search(local_evidence))
    if local_only:
        origin = ""
    weekdays = value.get("arrival_weekdays")
    arrivals = tuple(dict.fromkeys(day for day in weekdays if _weekday(day))) if isinstance(weekdays, list) else ()
    departure_weekday = value.get("departure_weekday")
    departure_time = _string(value.get("departure_time"), 5)
    amounts = {float((match[1] or match[2]).replace(",", "")) for match in _DOLLARS.finditer(text)}
    trip_days, days = _lengths(value, text)
    requested_activity_days = days
    if days is None and trip_days is None and _NAMED_BREAK.search(text) and not (arrival and departure):
        trip_days = 7
    travel_days = 2 if origin else 0
    span = (departure - arrival).days + 1 if arrival is not None and departure is not None else None
    if any(count is not None and count > MAX_TRIP_DAYS for count in (
        trip_days, span, requested_activity_days + travel_days if requested_activity_days is not None else None,
    )):
        raise RequestError(TRIP_LIMIT_MESSAGE)
    if days is None:
        if trip_days is not None:
            days = trip_days - travel_days
        elif arrival is not None and departure is not None:
            days = (departure - arrival).days + 1 - travel_days
    if days is not None and days < 1:
        raise RequestError("Choose dates with at least one full activity day, allowing for any travel days.")
    must_do = tuple(item for item in _list(value.get("must_do"), 8) if _name_key(item) in _name_key(text))
    occupancy = {}
    for match in _OCCUPANCY.finditer(text):
        count = match["count"].lower()
        unit = "adults" if match["unit"].lower().startswith("adult") else "rooms"
        occupancy[unit] = int(count) if count.isdigit() else _NUMBER_WORDS[count]
    if any(count < 1 for count in occupancy.values()):
        raise RequestError("Specify at least one adult and one room for a hotel search.")
    intercity_mode = _string(value.get("intercity_mode"), 10)
    return TripRequest(
        city=primary.name,
        country_code=primary.country_code,
        origin=origin or None,
        month=month or None,
        arrival_date=arrival,
        departure_date=departure,
        arrival_weekdays=arrivals,
        departure_weekday=departure_weekday if _weekday(departure_weekday) else None,
        departure_time=_quoted_time(departure_time, text),
        activity_days=days if days is not None else 2,
        nature_day=value.get("nature_day") is True,
        rental_car=value.get("rental_car") is True,
        hotel_near_transit=value.get("hotel_near_transit") is True,
        airport_car_return=value.get("airport_car_return") is True,
        hotel_nightly_usd=_budget(value.get("hotel_nightly_usd"), amounts),
        rental_total_usd=_budget(value.get("rental_total_usd"), amounts),
        must_do=must_do,
        interests=_list(value.get("interests"), 5),
        trip_days=trip_days,
        local_only=local_only,
        cities=cities,
        countries=countries,
        return_city=_route_place(value["return_city"], text) if value.get("return_city") is not None else None,
        return_to_first_city=value.get("return_to_first_city") is True,
        intercity_mode=intercity_mode if intercity_mode in {"flight", "bus", "train", "drive"} else None,
        requested_activity_days=requested_activity_days,
        hotel_adults=occupancy.get("adults", 1),
        hotel_rooms=occupancy.get("rooms", 1),
    )


def trip_completion(
    text: str, settings: ParleySettings, today: date, transport: ParleyTransport | None = None, *,
    earlier_messages: tuple[str, ...] = (), clarification_field: str | None = None,
    comparison: dict | None = None,
) -> dict:
    if not 0 < len(text.strip()) <= _MESSAGE_LIMIT:
        raise RequestError(f"Describe your trip in {_MESSAGE_LIMIT:,} characters or fewer.")
    payload = json.dumps({
        "text": text.strip(), "today": today.isoformat(), "earlier_messages": earlier_messages,
        "clarification_field": clarification_field, "comparison": comparison,
    }, ensure_ascii=False)
    try:
        result = (transport or chat_completion)(settings, _PROMPT.read_text(encoding="utf-8"), payload)
    except RequestError:
        raise
    except (OSError, ValueError) as error:
        raise RequestError("Parley could not read the trip brief. Try again.") from error
    if not isinstance(result, dict):
        raise RequestError("Parley returned an invalid trip response. Try again.")
    return result


def interpret_trip(text: str, settings: ParleySettings, today: date, transport: ParleyTransport | None = None) -> TripRequest:
    return decode_brief(trip_completion(text, settings, today, transport), text, today)


def select_dates(request: TripRequest, today: date, *, route_stops: int = 1) -> TripDates:
    flight = bool(request.origin)
    travel_days = 2 if flight else 0
    calendar_days = request.trip_days
    if calendar_days is None and request.arrival_date and request.departure_date:
        calendar_days = (request.departure_date - request.arrival_date).days + 1
    if calendar_days is not None and calendar_days > MAX_TRIP_DAYS:
        raise RequestError(TRIP_LIMIT_MESSAGE)
    required_days = request.activity_days
    if route_stops > 1:
        visits = request.requested_activity_days or (request.activity_days if calendar_days is None else 0)
        required_days = max(route_stops, visits) + route_stops - 1
        if calendar_days is not None and required_days + travel_days > calendar_days:
            raise RequestError("This route needs at least one activity day in each city and a day between cities. Add days or choose fewer stops.")
    minimum_span = required_days + travel_days - 1
    if minimum_span >= MAX_TRIP_DAYS:
        raise RequestError(TRIP_LIMIT_MESSAGE)
    exact_span = request.trip_days - 1 if request.trip_days is not None else None
    if exact_span is not None and exact_span < minimum_span:
        raise RequestError("The trip length leaves too few full activity days after travel. Adjust the trip length or activity days.")
    span = exact_span if exact_span is not None else minimum_span
    if request.arrival_date:
        starts = [request.arrival_date]
    elif request.departure_date and (exact_span is not None or not request.month):
        starts = [request.departure_date - timedelta(days=span)]
    elif request.month:
        year, month = map(int, request.month.split("-"))
        starts = [date(year, month, day) for day in range(1, calendar.monthrange(year, month)[1] + 1)]
    else:
        starts = [today + timedelta(days=offset) for offset in range(1, 15)]

    options = []
    for start in starts:
        if start < today or (request.arrival_weekdays and start.weekday() not in request.arrival_weekdays):
            continue
        earliest_end = start + timedelta(days=span)
        if request.departure_date:
            end = request.departure_date
        elif exact_span is not None:
            end = earliest_end
        elif request.departure_weekday is not None:
            # A travel weekend must use the next specified return weekday, even when it is too short.
            week = start if span < 7 else earliest_end
            end = week + timedelta(days=(request.departure_weekday - week.weekday()) % 7)
        else:
            end = earliest_end
        if end < earliest_end or (end - start).days >= MAX_TRIP_DAYS:
            continue
        if exact_span is not None and end != earliest_end:
            continue
        if request.departure_weekday is not None and end.weekday() != request.departure_weekday:
            continue
        options.append((start, end))

    if not options:
        raise RequestError("The arrival and return constraints leave too few full activity days. Try an earlier arrival or a later return.")
    start, end = options[0]
    first_activity = start + _DAY if flight else start
    activity_count = (end - start).days + 1 - travel_days if route_stops > 1 else request.activity_days
    days = tuple(first_activity + timedelta(days=offset) for offset in range(activity_count))
    return TripDates(start, end, days, tuple(options[1:4]))
