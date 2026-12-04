import math
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fia.actions import ApprovalError
from fia.contracts import ClosureEvent, DemoClock, Interval, Plan, Place, RequestError, Stop, VerifiedPlan, clock_time
from fia.data import TripData
from fia.llm.outputs import ChangeReview
from fia.llm.parley import ParleyParser, ParleySettings
from fia.live.intake import MAX_TRIP_DAYS, RoutePlace, TripClarification, TripDates, TripRequest, interpret_trip, select_dates
from fia.live.optimizer import optimize_day
from fia.live.progress import checkpoint, submit
from fia.live.research import Listing, MetroLine, Research, Source, distance_km, normalized, research_trip, route_matrix, weather_forecast
from fia.live.routes import StayDates, discover_route, split_stays
from fia.live.transport import Journey, JourneyMatrix, choose_journeys, directions
from fia.live.visits import research_visits
from fia.tools import ItineraryTools
from fia.verifier import verify_itinerary


@dataclass(frozen=True)
class LiveDay:
    date: date
    label: str
    mode: str
    data: TripData
    plan: VerifiedPlan
    entries: dict[str, Listing]
    hours: dict[str, str]
    routing_source: Source | None
    optimizer: str
    warnings: tuple[str, ...]
    stay_index: int = 0
    excursion: Listing | None = None
    journeys: dict[str, dict[str, Journey]] = field(default_factory=dict)


@dataclass(frozen=True)
class LiveStay:
    dates: StayDates
    research: Research
    hotels: tuple[Listing, ...]

    @property
    def base_name(self) -> str:
        return self.hotels[0].name if self.hotels else f"{self.research.destination.name} city center"

    @property
    def base(self) -> tuple[float, float]:
        return self.hotels[0].coordinates if self.hotels else self.research.destination.coordinates


@dataclass(frozen=True)
class LiveTrip:
    request: TripRequest
    dates: TripDates
    stays: tuple[LiveStay, ...]
    days: tuple[LiveDay, ...]
    transfers: tuple[dict, ...]
    offers: tuple[dict, ...]
    warnings: tuple[str, ...]
    checked_at: str
    model: str
    changes: tuple[dict, ...] = ()
    route_sources: tuple[Source, ...] = ()

    @property
    def research(self) -> Research:
        return self.stays[0].research

    @property
    def base_name(self) -> str:
        return " → ".join(stay.base_name for stay in self.stays)


_WEEKDAYS = {day: i for i, day in enumerate(("mo", "tu", "we", "th", "fr", "sa", "su"))}
_DAY_TOKEN = r"(?:Mon(?:day)?|Tue(?:s(?:day)?)?|Wed(?:nesday)?|Thu(?:rs(?:day)?)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|Mo|Tu|We|Th|Fr|Sa|Su)"
_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
_RULE = re.compile(rf"^(?:(Daily|{_DAY_TOKEN}(?:\s*-\s*{_DAY_TOKEN})?)\s+)?{_CLOCK}\s*-\s*{_CLOCK}$", re.I)
_DAY_BOUNDS = Interval(9 * 60, 18 * 60)
_LUNCH_BREAK = Interval(12 * 60 + 30, 13 * 60 + 30)
_LUNCH_MEAL_MINUTES = 40
_LUNCH_BUFFER_MINUTES = 5


def _minutes(hour: str, minute: str | None, period: str | None) -> int | None:
    h, m = int(hour), int(minute or 0)
    if m > 59 or (period and not 1 <= h <= 12) or (not period and (h > 24 or h == 24 and m)):
        return None
    if period:
        h = h % 12 + (12 if period.lower() == "pm" else 0)
    return h * 60 + m


def opening_windows(text: str | None, day: date) -> tuple[Interval, ...] | None:
    if not text:
        return None
    if text.strip() == "24/7":
        return (Interval(0, 1_440),)
    result = []
    for rule in text.replace("–", "-").replace("—", "-").split(";"):
        rule = rule.strip().rstrip(".")
        if re.fullmatch(rf"(?:PH|{_DAY_TOKEN})\s+(?:off|closed)", rule, re.I):
            continue
        prior_weekdays = None
        for part in rule.split(","):
            match = _RULE.fullmatch(part.strip())
            if not match:
                return None
            weekdays, h1, m1, p1, h2, m2, p2 = match.groups()
            prior_weekdays = weekdays or prior_weekdays
            if not ((m1 and m2) or (p1 and p2)):
                return None
            start, end = _minutes(h1, m1, p1), _minutes(h2, m2, p2)
            if start is None or end is None or end == start:
                return None
            low, high = 0, 6
            if prior_weekdays and prior_weekdays.lower() != "daily":
                first, _, last = prior_weekdays.lower().partition("-")
                low = _WEEKDAYS[first.strip()[:2]]
                high = _WEEKDAYS[last.strip()[:2]] if last else low
            if (day.weekday() - low) % 7 <= (high - low) % 7:
                result.append(Interval(start, end if end > start else 1_440))
            if end < start and end and (day.weekday() - 1 - low) % 7 <= (high - low) % 7:
                result.append(Interval(0, end))
    return tuple(sorted(result, key=lambda window: window.start))


def _listing_hours(listing: Listing, day: date, bounds: Interval) -> tuple[tuple[Interval, ...], str]:
    mapped = opening_windows(listing.mapped_hours, day)
    guide = opening_windows(listing.hours, day)
    if mapped is not None and guide is not None and mapped != guide:
        intersection = tuple(
            Interval(max(left.start, right.start), min(left.end, right.end))
            for left in mapped for right in guide if max(left.start, right.start) < min(left.end, right.end)
        )
        return intersection, "Sources disagree. The plan uses only the overlap."
    if mapped is not None:
        label = "Usual hours agree across OpenStreetMap and Wikivoyage." if guide is not None else "Usual hours from OpenStreetMap. Confirm exceptions."
        return mapped, label
    if guide is not None:
        return guide, "Usual hours from Wikivoyage. Confirm exceptions."
    return (bounds,), "Opening hours unconfirmed. The suggested time needs a check."


def _hotel_options(research: Research, request: TripRequest) -> tuple[Listing, ...]:
    center = research.destination.coordinates
    return tuple(sorted(research.hotels, key=lambda hotel: (
        "hostel" in hotel.name.casefold() and "hotel" not in hotel.name.casefold(),
        request.hotel_nightly_usd is not None and not hotel.budget,
        not bool(hotel.website),
        min((distance_km(hotel.coordinates, stop.coordinates) for stop in research.transit), default=10)
        if request.hotel_near_transit else 0,
        distance_km(center, hotel.coordinates),
    ))[:3])


def _visit_length(listing: Listing) -> int:
    if listing.visit_minutes:
        return listing.visit_minutes
    if listing.category == "nature":
        return 150
    if re.search(r"\b(?:museum|museo|gallery|galeria|zoo|jardin|garden)\b", normalized(listing.name)):
        return 90
    return 60


def _journey_matrix(points: dict[str, tuple[float, float]], metro: tuple[MetroLine, ...], rental: bool) -> JourneyMatrix:
    if len(points) == 1:
        walking = driving = ({"base": {"base": 0}}, None)
    elif rental:
        walking = driving = route_matrix(points, driving=True)
    else:
        walking = route_matrix(points, driving=False)
        close = all(distance_km(points["base"], point) <= 0.6 for point in points.values())
        driving = walking if close and all(max(row.values()) <= 22 for row in walking[0].values()) else route_matrix(points, driving=True)
    return choose_journeys(points, walking, driving, metro, rental=rental)


def _day_trip(day: date, label: str, candidates: tuple[Listing, ...], required: frozenset[str], stay: LiveStay,
              routes: JourneyMatrix, driving: bool, stay_index: int,
              excursion: Listing | None = None) -> LiveDay:
    checkpoint()
    research = stay.research
    bounds = _DAY_BOUNDS
    place_records = {}
    hours = {}
    for listing in candidates:
        windows, label_hours = _listing_hours(listing, day, bounds)
        hours[listing.id] = label_hours
        duration = _visit_length(listing)
        place_records[listing.id] = Place(listing.id, listing.name, research.destination.name, duration, {day: windows}, (), listing.outdoor)
    route_source = routes.source
    points = ("base", *(item.id for item in candidates))
    journeys = routes.for_points(points)
    travel = {origin: {other: journey.minutes for other, journey in row.items()} for origin, row in journeys.items()}
    rainy = tuple(Interval(hour * 60, (hour + 1) * 60) for hour in (research.forecast or {}).get(day.isoformat(), ()))
    data = TripData(
        research.destination.name, research.destination.timezone, {day: bounds}, place_records, "base", travel,
        {day: rainy}, DemoClock(day, bounds.start), "", "", "",
        breaks={} if excursion else {day: (_LUNCH_BREAK,)},
    )
    if excursion:
        return LiveDay(day, label, "Excursion", data, VerifiedPlan(Plan(()), frozenset()), {}, {}, None, "", (), stay_index, excursion)
    warnings = []
    if route_source is None and candidates:
        warnings.append("Route service was unavailable. Transfers use rough estimates.")
    plan, optimizer = optimize_day(data, tuple(place_records.values()), required)
    violations = verify_itinerary(plan, data, required)
    if violations:
        warnings.extend(violation.message for violation in violations)
        plan = Plan(())
    if any("unconfirmed" in hours[stop.place_id] for stop in plan.stops):
        warnings.append("Some visit windows depend on unconfirmed opening hours.")
    if not plan.stops:
        warnings.append("This day is open. The available research and constraints did not yield a scheduled visit.")
    route_order = ("base", *(stop.place_id for stop in plan.stops), "base")
    modes = {journeys[left][right].mode for left, right in zip(route_order, route_order[1:]) if left != right}
    mode = "Drive" if driving else next(iter(modes)) if len(modes) == 1 else "Local transfers" if modes else "Walk"
    return LiveDay(day, label, mode, data, VerifiedPlan(plan, required),
                   {item.id: item for item in candidates}, hours, route_source if candidates else None, optimizer, tuple(warnings),
                   stay_index, journeys=journeys)


def _matches(stays: tuple[LiveStay, ...], required: tuple[str, ...]) -> dict[str, tuple[int, Listing] | None]:
    matches = {}
    listings = [(index, place) for index, stay in enumerate(stays)
                for place in (*stay.research.places, *stay.research.excursions, *stay.research.dining)]
    for name in required:
        normalized_name = normalized(name)
        exact = [(i, p) for i, p in listings if any(normalized(item) == normalized_name for item in (p.name, *p.aliases))]
        close = [(i, p) for i, p in listings if len(normalized_name) >= 7 and f" {normalized_name} " in f" {normalized(p.name)} "]
        options = exact or close
        matches[name] = options[0] if options and len({(i, p.id) for i, p in options}) == 1 else None
    return matches


def _search(text: str) -> str:
    return "https://www.google.com/search?" + urlencode({"q": text})


def booking_url(name: str, stay: LiveStay, request: TripRequest) -> str:
    return "https://www.booking.com/searchresults.html?" + urlencode({
        "ss": f"{name}, {stay.research.destination.name}", "checkin": stay.dates.checkin.isoformat(),
        "checkout": stay.dates.checkout.isoformat(), "group_adults": request.hotel_adults, "no_rooms": request.hotel_rooms,
    })


def _anchor(request: TripRequest, dates: TripDates, research: Research, base: tuple[float, float]) -> tuple[dict, ...]:
    airport = research.airport
    if not request.origin:
        return ()
    if not airport or not airport.coordinates:
        return ({"day": dates.departure.isoformat(), "label": "Airport departure", "detail": "Airport location still needs confirmation before its transfer can be checked."},)
    travel, source = route_matrix({"base": base, "airport": airport.coordinates}, driving=True)
    departure = request.departure_time if request.departure_time is not None else 15 * 60
    terminal = departure - 180
    desk = 45 if request.rental_car and request.airport_car_return else 0
    leave = terminal - desk - travel["base"]["airport"] - 10
    if leave < 0:
        return ({"day": dates.departure.isoformat(), "label": "Airport departure", "detail": "This flight requires a transfer before midnight on the prior day. Change the booking or plan a separate airport stay."},)
    return ({
        "day": dates.departure.isoformat(), "label": f"Sunday return · {airport.airport_code}" if dates.departure.weekday() == 6 else f"Return · {airport.airport_code}",
        "leave": clock_time(leave), "terminal": clock_time(terminal), "flight": clock_time(departure),
        "airport": airport.name, "sources": [_source(s) for s in airport.sources] + ([_source(source)] if source else []),
        "detail": ("User-provided departure time." if request.departure_time is not None else "Provisional departure time for ground planning. Confirm the actual flight and its home arrival date.")
            + " Includes a 3-hour airport planning buffer" + (" and 45 minutes for rental return" if desk else "") + "."
            + (" Transfer time is estimated." if source is None else ""),
    },)


def _plan_stay(stay: LiveStay, stay_index: int, request: TripRequest, required: list[Listing],
               nature_day: bool, visited: set[str], *, nearby_nature: bool = False) -> tuple[list[LiveDay], list[str]]:
    research = stay.research
    center = research.destination.coordinates
    dates = stay.dates.activity_days
    warnings = []
    excursions = [place for place in required if place.category == "excursion"]
    if not excursions and len(dates) >= 3 and not nature_day:
        excursions = [place for place in research.excursions if place.id not in visited][:1]
    required = [place for place in required if place.category != "excursion"]
    capacity = len(dates) - int(bool(required or nature_day))
    if len(excursions) > capacity:
        warnings.extend(f'There is no full excursion day for "{place.name}".' for place in excursions[capacity:])
    excursions = excursions[:capacity]
    # Leave a local day before onward travel whenever the stay has room for it.
    excursion_start = max(0, len(dates) - len(excursions) - 1)
    excursion_days = dict(zip(range(excursion_start, excursion_start + len(excursions)), excursions, strict=True))
    local_days = [index for index in range(len(dates)) if index not in excursion_days]
    nature_index = local_days[-1] if nature_day else None
    city_days = [index for index in local_days if index != nature_index]
    nature = sorted((p for p in research.places if is_nature(p) and (0 if nearby_nature else 5) <= distance_km(center, p.coordinates) <= 85),
                    key=lambda p: (not any(s.label == "Wikivoyage" for s in p.sources), distance_km(center, p.coordinates)))
    landmarks = sorted(
        (p for p in research.places if p.category != "nature" and distance_km(center, p.coordinates) < 20),
        key=lambda p: (
            not any(source.label == "Wikivoyage" for source in p.sources),
            -(len(p.sources) + bool(p.hours or p.mapped_hours)),
            -sum(normalized(interest).rstrip("s") in normalized(p.name) for interest in request.interests),
            not bool(p.visit_minutes),
            distance_km(center, p.coordinates),
        ),
    )
    if nature_day and not nature:
        warnings.append("No sufficiently sourced nature stop outside the city was found. The nature day needs a destination.")
    assignments = {index: [] for index in local_days}
    for item in required:
        if nature_index is not None and (item.category == "nature" or not city_days):
            index = nature_index
        else:
            index = min(city_days, key=lambda i: (not _listing_hours(item, dates[i], _DAY_BOUNDS)[0], len(assignments[i])))
        assignments[index].append(item)

    occupied = visited | {item.id for item in required}
    landmarks = [item for item in landmarks if item.id not in occupied][:6 * len(city_days)]
    nature = [item for item in nature if item.id not in occupied][:6]
    points = {False: {"base": stay.base}, True: {"base": stay.base}}
    points[False].update((item.id, item.coordinates) for item in landmarks)
    for index, items in assignments.items():
        driving = index == nature_index and request.rental_car
        points[driving].update((item.id, item.coordinates) for item in items)
    if nature_index is not None:
        points[request.rental_car].update((item.id, item.coordinates) for item in nature)
    matrices = {driving: _journey_matrix(locations, research.metro, driving) for driving, locations in points.items()}
    days = []
    city_days_left = len(city_days)
    for index, day in enumerate(dates):
        excursion = excursion_days.get(index)
        if excursion:
            days.append(_day_trip(day, "Full-day excursion", (), frozenset(), stay, matrices[False], False, stay_index, excursion))
            visited.add(excursion.id)
            continue
        outdoor = index == nature_index
        driving = outdoor and request.rental_car
        selected = assignments[index]
        required_ids = frozenset(item.id for item in selected)
        available = [item for item in (nature if outdoor else landmarks) if item.id not in occupied]
        capacity = 1
        if outdoor and nearby_nature and selected and not any(is_nature(item) for item in selected):
            capacity = len(selected) + 1
        if not outdoor:
            capacity = min(6, (len(available) + city_days_left - 1) // city_days_left)
            city_days_left -= 1
        open_items = [item for item in available if any(
            min(window.end, _DAY_BOUNDS.end) - max(window.start, _DAY_BOUNDS.start) >= _visit_length(item)
            for window in _listing_hours(item, day, _DAY_BOUNDS)[0]
        )]
        selected.extend(open_items[:max(0, capacity - len(selected))])
        built = _day_trip(day, "Nature day" if outdoor else "City day", tuple(selected), required_ids, stay, matrices[driving], driving, stay_index)
        days.append(built)
        occupied.update(stop.place_id for stop in built.plan.plan.stops)
        visited.update(stop.place_id for stop in built.plan.plan.stops)
    return days, warnings


def is_nature(place: Listing) -> bool:
    return place.category == "nature" or (place.outdoor and bool(re.search(r"\b(?:park|parque|forest|bosque|garden|jardin|lago|lake|trail|sendero|reserve|reserva)\b", normalized(place.name))))


def _intercity(from_stay: LiveStay, to_stay: LiveStay, mode: str | None) -> dict:
    origin, destination = from_stay.research.destination, to_stay.research.destination
    day = to_stay.dates.checkin.isoformat()
    from_airport, to_airport = from_stay.research.airport, to_stay.research.airport
    queries = {
        "flight": ("Check flights", f"flights {from_airport.airport_code if from_airport else origin.name} to {to_airport.airport_code if to_airport else destination.name}"),
        "bus": ("Check coach services", f"bus {origin.name} {origin.country} to {destination.name} {destination.country}"),
        "train": ("Check trains", f"train {origin.name} {origin.country} to {destination.name} {destination.country}"),
        "drive": ("Check driving route", f"drive {origin.name} {origin.country} to {destination.name} {destination.country}"),
    }
    modes = (mode,) if mode else (("flight", "bus") if from_airport and to_airport else ("bus", "flight"))
    detail = "A full day is reserved for the transfer. Check operator schedules and travel time before booking."
    if origin.country != destination.country:
        detail += " Confirm border crossing and entry requirements for your route."
    sources = [origin.source, destination.source]
    if mode == "drive":
        matrix, source = route_matrix({"from": from_stay.base, "to": to_stay.base}, driving=True)
        duration = matrix["from"]["to"]
        if source and duration >= 24 * 60:
            raise RequestError(f"The driving route from {origin.name} to {destination.name} cannot fit in one transfer day. Choose another transport mode or add an intermediate stop.")
        if source:
            sources.append(source)
            detail = f"The mapped drive takes about {duration // 60} h {duration % 60} min before any stops, traffic, or border checks. " + detail
    return {
        "kind": "intercity", "day": day, "from": origin.name, "to": destination.name,
        "label": f"Travel to {destination.name}", "detail": detail, "sources": [_source(source) for source in sources],
        "options": [{"label": queries[key][0], "url": _search(f"{queries[key][1]} {day}")} for key in modes],
    }


def rental_offers(request: TripRequest, stays: tuple[LiveStay, ...], days: tuple[LiveDay, ...]) -> tuple[dict, ...]:
    offers = []
    for index, stay in enumerate(stays):
        driving = sorted((day for day in days if day.stay_index == index and day.mode == "Drive" and day.plan.plan.stops),
                         key=lambda day: day.date)
        if not driving:
            continue
        first, last = driving[0], driving[-1]
        stop = first.plan.plan.stops[0]
        ready = clock_time(first.data.latest_departure(first.date, stop.start, first.data.transfer_time(first.data.origin_id, stop.place_id)))
        return_airport = request.airport_car_return and index == len(stays) - 1
        airport = stay.research.airport
        destination = stay.research.destination.name
        dropoff = airport.name if return_airport and airport else f"{destination} airport" if return_airport else destination
        return_day = stay.dates.checkout if return_airport else last.date
        cost = f" Recheck the ${request.rental_total_usd:g} cap for these dates." if request.rental_total_usd is not None else ""
        offers.append({
            "kind": "rental", "pickup": first.date.isoformat(), "return": return_day.isoformat(), "ready_by": ready,
            "airport_return": return_airport, "label": "Compare rental cars",
            "url": _search(f"car rental {destination} pickup {first.date} before {ready} return {dropoff} {return_day}"),
            "status": f"Pick up by {ready} on {first.date}; return on {return_day}. Confirm pickup hours and total price.{cost}",
        })
    return tuple(offers)


def _refresh_rental_offers(trip: LiveTrip) -> LiveTrip:
    rentals = rental_offers(trip.request, trip.stays, trip.days)
    had_airport_return = any(offer.get("airport_return") for offer in trip.offers)
    airport_return = any(offer["airport_return"] for offer in rentals)
    transfers = trip.transfers
    if had_airport_return != airport_return:
        stay = trip.stays[-1]
        request = replace(trip.request, rental_car=airport_return)
        transfers = tuple(item for item in transfers if item.get("kind") == "intercity") + _anchor(
            request, trip.dates, stay.research, stay.base,
        )
    offers = tuple(offer for offer in trip.offers if offer.get("kind") != "rental") + rentals
    return replace(trip, offers=offers, transfers=transfers)


def make_plan(request: TripRequest, dates: TripDates, research: Research | tuple[Research, ...], model: str,
              route_sources: tuple[Source, ...] = ()) -> LiveTrip:
    areas = (research,) if isinstance(research, Research) else research
    excursion_names = {normalized(place.name) for area in areas for place in area.excursions}
    if excursion_names:
        areas = tuple(replace(area, places=tuple(place for place in area.places if normalized(place.name) not in excursion_names))
                      for area in areas)
    windows = split_stays(tuple(RoutePlace(area.destination.name, area.destination.country_code) for area in areas), dates)
    stays = tuple(LiveStay(window, area, _hotel_options(area, request)) for window, area in zip(windows, areas, strict=True))
    required = {index: {} for index in range(len(stays))}
    for match in _matches(stays, request.must_do).values():
        if match is not None:
            index, place = match
            required[index][place.id] = place
    warnings = []
    days = []
    visited: dict[str, set[str]] = {}
    nature_at = next((index for index in reversed(range(len(stays))) if any(
        place.category == "nature" for place in stays[index].research.places
    )), len(stays) - 1) if request.nature_day else None
    for index, stay in enumerate(stays):
        name = stay.research.destination.name
        warnings.extend(f"{name}. {warning}" for warning in stay.research.gaps)
        if not stay.research.forecast:
            warnings.append(f"{name} has historical weather context. A forecast is needed closer to travel.")
        if not stay.hotels:
            warnings.append(f"{name} uses the city center as a provisional base. The live sources returned no mapped hotel.")
        planned, problems = _plan_stay(stay, index, request, list(required[index].values()), index == nature_at,
                                       visited.setdefault(name, set()))
        days.extend(planned)
        warnings.extend(f"{name}. {problem}" for problem in problems)

    offers = []
    first, last = stays[0], stays[-1]
    if request.origin:
        arrival = first.research.airport.airport_code if first.research.airport else first.research.destination.name
        departure = last.research.airport.airport_code if last.research.airport else last.research.destination.name
        if arrival == departure:
            offers.append({"label": "Compare round-trip flights", "url": _search(
                f"flights {request.origin} to {arrival} {dates.arrival} return {dates.departure}"
            ), "status": "Confirm arrival back home on your return date and the total fare"})
        else:
            for origin, destination, day in ((request.origin, arrival, dates.arrival), (departure, request.origin, dates.departure)):
                offers.append({"label": f"Compare flights from {origin} to {destination}",
                               "url": _search(f"flights {origin} to {destination} {day}"),
                               "status": "Compare arrival times, connections, and total fares"})
    rentals = rental_offers(request, stays, tuple(days))
    offers.extend(rentals)
    transfers = tuple(_intercity(current, following, request.intercity_mode) for current, following in zip(stays, stays[1:]))
    anchor_request = replace(request, rental_car=any(offer["airport_return"] for offer in rentals))
    return LiveTrip(
        request, dates, stays, tuple(days), transfers + _anchor(anchor_request, dates, last.research, last.base), tuple(offers),
        tuple(warnings), datetime.now().astimezone().isoformat(timespec="seconds"), model, route_sources=route_sources,
    )


def enrich_visits(trip: LiveTrip, settings: ParleySettings, only_days: frozenset[date] | None = None) -> LiveTrip:
    checkpoint("verify")
    def visit_key(stay: LiveStay, place: Listing) -> tuple[str, str]:
        return stay.research.destination.name, place.id

    visits = {}
    for day in trip.days:
        if only_days is not None and day.date not in only_days:
            continue
        stay = trip.stays[day.stay_index]
        listed = (day.excursion,) if day.excursion else tuple(day.entries[stop.place_id] for stop in day.plan.plan.stops)
        for place in listed:
            if place.visit_evidence is None or (place.category == "excursion" and place.tour_source is None):
                visits[visit_key(stay, place)] = stay.research.destination, place
    checked = {key: place for key, place in research_visits(visits, settings).items() if place != visits[key][1]}
    if not checked:
        return _refresh_rental_offers(trip)

    stays = tuple(replace(stay, research=replace(
        stay.research,
        places=tuple(checked.get(visit_key(stay, place), place) for place in stay.research.places),
        excursions=tuple(checked.get(visit_key(stay, place), place) for place in stay.research.excursions),
    )) for stay in trip.stays)
    days = []
    for day in trip.days:
        stay = stays[day.stay_index]
        if only_days is not None and day.date not in only_days:
            days.append(day)
            continue
        if day.excursion:
            days.append(replace(day, excursion=checked.get(visit_key(stay, day.excursion), day.excursion)))
            continue
        scheduled = tuple(day.entries[stop.place_id] for stop in day.plan.plan.stops)
        candidates = tuple(checked.get(visit_key(stay, place), place) for place in scheduled)
        if not day.journeys or scheduled == candidates:
            days.append(day)
            continue
        if all(_visit_length(before) == _visit_length(after) for before, after in zip(scheduled, candidates, strict=True)):
            days.append(replace(day, entries={**day.entries, **{place.id: place for place in candidates}}))
            continue
        routes = JourneyMatrix(day.journeys, day.routing_source)
        updated = _day_trip(day.date, day.label, candidates, day.plan.must_do_ids, stay, routes, day.mode == "Drive", day.stay_index)
        remaining = {stop.place_id for stop in updated.plan.plan.stops}
        trimmed = [place.name for place in candidates if place.id not in remaining]
        if trimmed:
            updated = replace(updated, warnings=(*updated.warnings, f"Visit lengths and opening windows left out {', '.join(trimmed)}."))
        days.append(updated)
    return _refresh_rental_offers(replace(trip, stays=stays, days=tuple(days)))


def plan_live(request: str | TripRequest, settings: ParleySettings, today: date | None = None) -> LiveTrip:
    today = today or date.today()
    if isinstance(request, str):
        request = interpret_trip(request, settings, today)
    if not request.origin and not request.local_only:
        destination = " and ".join(place.name for place in request.cities or request.countries) or request.city
        raise TripClarification("origin", f"Where will you start your trip to {destination}? Enter a city or airport, or say you want a local itinerary only.")
    if request.countries and not (request.trip_days or (request.arrival_date and request.departure_date) or request.requested_activity_days):
        duration = min(MAX_TRIP_DAYS, 4 + 3 * len(request.countries))
        request = replace(request, trip_days=duration, activity_days=duration - (2 if request.origin else 0))
    checkpoint("research")
    route, route_sources = discover_route(request, settings)
    return plan_route(request, route, settings, today, route_sources)


def plan_route(request: TripRequest, route: tuple[RoutePlace, ...], settings: ParleySettings, today: date,
               route_sources: tuple[Source, ...] = (), previous: LiveTrip | None = None) -> LiveTrip:
    date_request = replace(request, arrival_date=previous.dates.arrival, departure_date=previous.dates.departure) if previous else request
    dates = select_dates(date_request, today, route_stops=len(route))
    windows = split_stays(route, dates)
    checkpoint("research")
    city_windows: dict[RoutePlace, tuple[date, date]] = {}
    for window in windows:
        start, _ = city_windows.get(window.city, (window.checkin, window.checkout))
        city_windows[window.city] = start, window.checkout
    reused = {city: stay.research for city, (start, end) in city_windows.items() for stay in (previous.stays if previous else ())
              if normalized(stay.dates.city.name) == normalized(city.name) and stay.dates.city.country_code == city.country_code
              and (stay.dates.checkin, stay.dates.checkout) == (start, end)}
    with ThreadPoolExecutor(max_workers=3) as pool:
        work = {city: submit(pool, research_trip, replace(request, city=city.name, country_code=city.country_code), start, end, today)
                for city, (start, end) in city_windows.items() if city not in reused}
        areas = tuple(reused[window.city] if window.city in reused else work[window.city].result() for window in windows)
    checkpoint("schedule")
    trip = make_plan(request, dates, areas, settings.model, route_sources)
    if not previous:
        return enrich_visits(trip, settings)
    unchanged = {index: before for index, window in enumerate(windows) if window.city in reused
                 for before, stay in enumerate(previous.stays) if stay.dates == window}
    prior_days = {(day.stay_index, day.date): day for day in previous.days}
    changed_dates = frozenset(day.date for day in trip.days if day.stay_index not in unchanged)
    days = tuple(replace(prior_days[(unchanged[day.stay_index], day.date)], stay_index=day.stay_index)
                 if day.stay_index in unchanged else day for day in trip.days)
    return enrich_visits(replace(trip, days=days), settings, changed_dates)


def _closure_target(trip: LiveTrip, day: date, name: str) -> Stop:
    key = normalized(name)
    candidates = [
        (stop, normalized(item.entries[stop.place_id].name))
        for item in trip.days for stop in item.plan.plan.stops
    ]
    matches = [stop for stop, listing_name in candidates if key == listing_name]
    if not matches:
        key = key.removeprefix("the ")
    if not matches and len(key) >= 3:
        matches = [stop for stop, listing_name in candidates if f" {key} " in f" {listing_name} "]
    selected = [stop for stop in matches if stop.day == day]
    if len(selected) == 1:
        return selected[0]
    if not selected and len(matches) == 1:
        raise RequestError(f"That stop is scheduled on {matches[0].day.isoformat()}. Select that activity day for the repair.")
    raise RequestError("Which stop is closed? Use the name shown in the itinerary for the selected day.")


def repair_live(
    trip: LiveTrip | None, day: date | None, text: str, settings: ParleySettings, *, comparison: dict | None = None,
) -> LiveTrip | ChangeReview:
    if not 0 < len(text.strip()) <= 200:
        raise RequestError("Describe the change in 200 characters or fewer.")
    current = next((item for item in trip.days if item.date == day), None) if trip else None
    itinerary = None
    if trip:
        city = trip.stays[current.stay_index].research.destination if current else trip.research.destination
        itinerary = {
            "selected_day": day.isoformat() if day else None,
            "activity_days": [item.date.isoformat() for item in trip.days if not item.excursion],
            "city": city.name, "timezone": city.timezone,
            "return_transfer": [{key: transfer[key] for key in ("day", "terminal", "airport") if key in transfer}
                                for transfer in trip.transfers if transfer.get("kind") != "intercity"],
            "intercity_transfers": [{key: transfer[key] for key in ("day", "from", "to")}
                                   for transfer in trip.transfers if transfer.get("kind") == "intercity"],
            "stops": [{
                "name": current.entries[stop.place_id].name, "start": clock_time(stop.start), "end": clock_time(stop.end),
                "required": stop.place_id in current.plan.must_do_ids, "pinned": stop.pinned,
                "outdoors": current.data.places[stop.place_id].outdoor,
            } for stop in current.plan.plan.stops] if current else [],
        }
    reported = ParleyParser(settings).repair_event(text, itinerary=itinerary, comparison=comparison)
    if isinstance(reported, ChangeReview):
        return reported
    if trip is None:
        raise ApprovalError("Save the itinerary before previewing a repair.")
    if day is None or current is None:
        raise RequestError("Select an activity day in this trip.")
    if current.excursion:
        raise RequestError("This day is reserved for an excursion. Confirm changes to transportation or admission with the operator.")
    stay = trip.stays[current.stay_index]
    event = _closure_target(trip, day, reported.place) if isinstance(reported, ClosureEvent) else reported
    try:
        now = datetime.now(ZoneInfo(stay.research.destination.timezone))
    except ZoneInfoNotFoundError:
        now = datetime.now()
    if day < now.date():
        raise RequestError("Choose today or a future activity day to preview a repair.")
    clock = DemoClock(day, now.hour * 60 + now.minute) if day == now.date() else current.data.clock
    checkpoint("research")
    points = {"base": stay.base, **{key: item.coordinates for key, item in current.entries.items()}}
    routes = _journey_matrix(points, stay.research.metro, current.mode == "Drive")
    journeys = routes.journeys
    travel = {origin: {other: leg.minutes for other, leg in row.items()} for origin, row in journeys.items()}
    route_source = routes.source
    warnings = list(current.warnings)
    if route_source is None:
        travel, route_source = current.data.travel, current.routing_source
        journeys = current.journeys
        warnings.append("Route refresh was unavailable. This preview uses the saved travel times.")
    research = stay.research
    rain = current.data.rain
    if now.date() <= day <= now.date() + timedelta(days=15):
        try:
            forecast, source = weather_forecast(research.destination, day, day)
            rain = {day: tuple(Interval(hour * 60, (hour + 1) * 60) for hour in forecast.get(day.isoformat(), ()))}
            research = replace(research, forecast={**(research.forecast or {}), **forecast}, sources=tuple(dict.fromkeys((*research.sources, source))))
        except (OSError, ValueError, KeyError, TypeError):
            warnings.append("The hourly forecast could not be refreshed for this preview.")
    live_data = replace(current.data, clock=clock, travel=travel, rain=rain)
    checkpoint("schedule")
    if isinstance(event, Stop):
        place = live_data.places[event.place_id]
        reported_closed = replace(place, hours={**place.hours, day: ()})
        live_data = replace(live_data, places={**live_data.places, place.id: reported_closed})
        repaired = ItineraryTools(live_data).preview_closure(current.plan, place.id)
        changes = ({"name": place.name, "day": day.isoformat(), "before": clock_time(event.start), "after": "Removed · reported closed"},)
        if not repaired.plan.stops:
            warnings.append("The reported closure leaves this activity day open.")
    else:
        repaired = ItineraryTools(live_data).preview_delay(current.plan, event)
        changes = tuple({
            "name": current.entries[item.before.place_id].name, "day": day.isoformat(),
            "before": clock_time(item.before.start), "after": clock_time(item.after.start),
        } for item in repaired.changes)
    refreshed = replace(current, data=live_data, plan=repaired, routing_source=route_source,
                        journeys=journeys, warnings=tuple(dict.fromkeys(warnings)))
    days = tuple(refreshed if item.date == day else item for item in trip.days)
    stays = tuple(replace(item, research=research) if index == current.stay_index else item for index, item in enumerate(trip.stays))
    checkpoint("verify")
    return _refresh_rental_offers(replace(trip, days=days, stays=stays, changes=changes,
                                         checked_at=datetime.now().astimezone().isoformat(timespec="seconds")))


def rental_change_facts(before: LiveTrip, after: LiveTrip) -> list[str]:
    def window(trip: LiveTrip) -> str:
        return "; ".join(f"pickup {offer['pickup']} by {offer['ready_by']}, return {offer['return']}"
                         for offer in trip.offers if offer.get("kind") == "rental")

    old, new = window(before), window(after)
    if old == new:
        return []
    facts = [f"Rental window changed from {old or 'no rental driving'} to {new or 'no rental driving'}."]
    if new and after.request.rental_total_usd is not None:
        facts.append(f"Recheck the ${after.request.rental_total_usd:g} rental cap for the revised dates.")
    return facts


def compare_trips(before: LiveTrip | None, after: LiveTrip | None) -> list[str]:
    if before is None or after is None:
        return []
    facts = []
    previous_values = {
        "Route": " → ".join(stay.research.destination.name for stay in before.stays),
        "Starting point": before.request.origin or "local itinerary",
        "Trip dates": f"{before.dates.arrival} through {before.dates.departure}",
        "Full activity days": len(before.days),
        "Base": before.base_name,
        "Nightly hotel budget": before.request.hotel_nightly_usd,
        "Rental budget": before.request.rental_total_usd,
    }
    current_values = {
        "Route": " → ".join(stay.research.destination.name for stay in after.stays),
        "Starting point": after.request.origin or "local itinerary",
        "Trip dates": f"{after.dates.arrival} through {after.dates.departure}",
        "Full activity days": len(after.days),
        "Base": after.base_name,
        "Nightly hotel budget": after.request.hotel_nightly_usd,
        "Rental budget": after.request.rental_total_usd,
    }
    for label, old in previous_values.items():
        new = current_values[label]
        if old != new:
            if "budget" in label:
                old = f"${old:g}" if old is not None else "no stated cap"
                new = f"${new:g}" if new is not None else "no stated cap"
            facts.append(f"{label} changed from {old} to {new}.")

    facts.extend(rental_change_facts(before, after))

    def visits(trip: LiveTrip) -> dict[tuple[str, str], tuple[str, Stop]]:
        return {(day.data.city, stop.place_id): (day.entries[stop.place_id].name, stop)
                for day in trip.days for stop in day.plan.plan.stops}

    def window(stop: Stop) -> str:
        return f"{stop.day} at {clock_time(stop.start)}–{clock_time(stop.end)}"

    previous_visits = visits(before)
    current_visits = visits(after)
    for place_id, (name, old) in previous_visits.items():
        if place_id not in current_visits:
            facts.append(f"Removed {name} on {window(old)}.")
        elif old != current_visits[place_id][1]:
            facts.append(f"Moved {name} from {window(old)} to {window(current_visits[place_id][1])}.")
    for place_id, (name, new) in current_visits.items():
        if place_id not in previous_visits:
            facts.append(f"Added {name} on {window(new)}.")

    before_days = {(day.date, day.data.city): day for day in before.days}
    for day in after.days:
        old_day = before_days.get((day.date, day.data.city))
        if old_day and old_day.label != day.label:
            facts.append(f"{day.data.city} on {day.date} changed from {old_day.label.lower()} to {day.label.lower()}.")
        if old_day and old_day.mode != day.mode and not (old_day.excursion or day.excursion):
            facts.append(f"Transport in {day.data.city} on {day.date} changed from {old_day.mode.lower()} to {day.mode.lower()}.")

    for trip, other, action in ((before, after, "Removed"), (after, before, "Added")):
        intercity = {(leg["day"], leg["from"], leg["to"]) for leg in other.transfers if leg.get("kind") == "intercity"}
        excursions = {(day.date, day.excursion.name) for day in other.days if day.excursion}
        for leg in trip.transfers:
            if leg.get("kind") == "intercity" and (leg["day"], leg["from"], leg["to"]) not in intercity:
                facts.append(f"{action} the transfer from {leg['from']} to {leg['to']} on {leg['day']}.")
        for day in trip.days:
            if day.excursion and (day.date, day.excursion.name) not in excursions:
                facts.append(f"{action} the excursion to {day.excursion.name} on {day.date}.")
    previous_transfer = next((leg for leg in before.transfers if leg.get("kind") != "intercity"), {})
    current_transfer = next((leg for leg in after.transfers if leg.get("kind") != "intercity"), {})
    for key, label in (("day", "Airport transfer date"), ("airport", "Return airport"),
                       ("leave", "Time to leave for the airport"), ("terminal", "Airport arrival deadline"),
                       ("flight", "Planned departure time")):
        old, new = previous_transfer.get(key), current_transfer.get(key)
        if old != new:
            facts.append(f"{label} changed from {old or 'unavailable'} to {new or 'unavailable'}.")
    return facts


def _source(source: Source) -> dict:
    return {"label": source.label, "url": source.url}


def _map_link(listing: Listing) -> str | None:
    for source in listing.sources:
        if source.label.startswith("OpenStreetMap"):
            return source.url
    if listing.coordinates is None:
        return None
    lat, lon = listing.coordinates
    return f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=17/{lat}/{lon}"


def _listing_payload(item: Listing) -> dict:
    return {"name": item.name, "website": item.website, "map": _map_link(item), "sources": [_source(s) for s in item.sources]}


def _stays_payload(stay: LiveStay, request: TripRequest) -> dict:
    hotels = []
    research = stay.research
    for hotel in stay.hotels:
        transit = min(research.transit, key=lambda stop: distance_km(hotel.coordinates, stop.coordinates), default=None)
        proximity = f"{round(distance_km(hotel.coordinates, transit.coordinates) * 1000)} m straight-line to {transit.name}" if transit else None
        hotels.append({**_listing_payload(hotel), "rates": booking_url(hotel.name, stay, request), "transit": proximity,
                       "transit_map": _map_link(transit) if transit else None, "budget_listing": hotel.budget})
    return {
        "destination": research.destination.name, "country": research.destination.country, "timezone": research.destination.timezone,
        "checkin": stay.dates.checkin.isoformat(), "checkout": stay.dates.checkout.isoformat(),
        "nights": (stay.dates.checkout - stay.dates.checkin).days, "base": stay.base_name, "hotels": hotels,
        "weather": research.weather, "forecast_checked": research.forecast is not None,
        "sources": [_source(source) for source in research.sources],
    }


def _evening(day: LiveDay, stay: LiveStay) -> dict:
    bounds = Interval(18 * 60 + 30, 22 * 60)
    candidates = []
    for restaurant in stay.research.dining:
        windows, note = _listing_hours(restaurant, day.date, bounds)
        times = [max(19 * 60, window.start) for window in windows
                 if max(19 * 60, window.start) + 60 <= min(window.end, bounds.end)]
        if times:
            check = "unconfirmed" in note
            candidates.append((check, distance_km(stay.base, restaurant.coordinates), min(times), restaurant))
    candidates.sort(key=lambda row: (row[0], row[1], row[3].name.casefold()))
    return {
        "options": [{**_listing_payload(place), "time": clock_time(time), "cuisine": place.cuisine,
                     "check_hours": unconfirmed} for unconfirmed, _, time, place in candidates[:4]],
        "search": _search(f"dinner restaurants near {stay.base_name} {stay.research.destination.name} {day.date}"),
    }


def _lunch_break(day: LiveDay, stay: LiveStay, pause: Interval, legs: list[dict]) -> dict:
    last_leg = next((leg for leg in reversed(legs) if leg["end"] <= clock_time(pause.start)), None)
    anchor = day.entries.get(last_leg["to_id"]) if last_leg else None
    name, point = (anchor.name, anchor.coordinates) if anchor else (stay.base_name, stay.base)
    lunch = {"start": clock_time(pause.start), "end": clock_time(pause.end), "label": "Lunch break", "kind": "lunch",
             "search": _search(f"lunch restaurants near {name} {stay.research.destination.name}")}
    scheduled_ids = {stop.place_id for stop in day.plan.plan.stops}
    candidates = []
    for restaurant in stay.research.dining:
        if not restaurant.coordinates or not restaurant.sources or restaurant.id in scheduled_ids:
            continue
        distance = distance_km(point, restaurant.coordinates)
        # Keep the round trip within the break using the same walking estimate as the routing fallback.
        walk = math.ceil(distance * 1.45 * 60 / 4)
        latest = pause.end - walk - _LUNCH_MEAL_MINUTES - _LUNCH_BUFFER_MINUTES
        if pause.start + walk > latest:
            continue
        windows, note = _listing_hours(restaurant, day.date, pause)
        if "unconfirmed" in note:
            continue
        times = [max(window.start, pause.start + walk) for window in windows
                 if max(window.start, pause.start + walk) <= latest
                 and max(window.start, pause.start + walk) + _LUNCH_MEAL_MINUTES <= window.end]
        if times:
            candidates.append((walk, min(times), distance, restaurant, note))
    if candidates:
        walk, meal, _, restaurant, note = min(candidates, key=lambda option: (*option[:3], option[3].name.casefold()))
        lunch["restaurant"] = {**_listing_payload(restaurant), "cuisine": restaurant.cuisine, "walk_minutes": walk,
                               "meal_start": clock_time(meal), "meal_end": clock_time(meal + _LUNCH_MEAL_MINUTES),
                               "hours": note, "directions": directions(point, restaurant.coordinates, "walking")}
    return lunch


def _free_time(day: LiveDay, stay: LiveStay, legs: list[dict]) -> list[dict]:
    blocks = []
    pauses = day.data.breaks.get(day.date, ())
    for pause in pauses:
        blocks.append(_lunch_break(day, stay, pause, legs))
    after, previous = _DAY_BOUNDS.start, day.data.origin_id
    for stop in day.plan.plan.stops:
        end = day.data.latest_departure(day.date, stop.start, day.data.transfer_time(previous, stop.place_id))
        for pause in pauses:
            if pause.overlaps(after, end):
                if pause.start - after >= 100:
                    blocks.append({"start": clock_time(after), "end": clock_time(pause.start), "label": "Free time"})
                after = pause.end
        if end - after >= 100:
            blocks.append({"start": clock_time(after), "end": clock_time(end), "label": "Free time"})
        after, previous = stop.end, stop.place_id
    if day.plan.plan.stops:
        after = day.data.earliest_arrival(day.date, after, day.data.transfer_time(previous, day.data.destination_id))
    until = 18 * 60 + 30
    for pause in pauses:
        if pause.overlaps(after, until):
            if pause.start - after >= 100:
                blocks.append({"start": clock_time(after), "end": clock_time(pause.start), "label": "Free time"})
            after = pause.end
    if until - after >= 100:
        block = {"start": clock_time(after), "end": clock_time(until), "label": "Rest or explore near your stay"}
        nearby = []
        if not any(rain.overlaps(after, until) for rain in day.data.rain[day.date]):
            for place in stay.research.places:
                if not place.outdoor or place.id in day.entries or distance_km(stay.base, place.coordinates) > 1.5:
                    continue
                windows, evidence = _listing_hours(place, day.date, Interval(after, until))
                if "unconfirmed" not in evidence and any(
                    min(window.end, until - 25) - max(window.start, after + 25) >= 30 for window in windows
                ):
                    nearby.append(place)
        if nearby:
            block["option"] = _listing_payload(min(nearby, key=lambda place: distance_km(stay.base, place.coordinates)))
        blocks.append(block)
    return blocks


def _local_legs(day: LiveDay, stay: LiveStay) -> list[dict]:
    stops = day.plan.plan.stops
    if not stops or not day.journeys:
        return []
    base = day.data.origin_id
    points = {base: (stay.base_name, stay.base), **{key: (item.name, item.coordinates) for key, item in day.entries.items()}}
    sequence = (base, *(stop.place_id for stop in stops), day.data.destination_id)
    legs = []
    for index, (left, right) in enumerate(zip(sequence, sequence[1:])):
        journey = day.journeys[left][right]
        mode = {"Walk": "walking", "Metro": "transit"}.get(journey.mode, "driving")
        start_name, start_point = points[left]
        end_name, end_point = points[right]
        allowance = day.data.transfer_time(left, right)
        if index < len(stops):
            leaves = day.data.latest_departure(day.date, stops[index].start, allowance)
        else:
            leaves = day.data.earliest_arrival(day.date, stops[-1].end, allowance) - allowance
        directions_label = {"walking": "Walking directions", "transit": "Transit directions", "driving": "Driving directions"}[mode]
        route = {"label": directions_label, "url": directions(start_point, end_point, mode)}
        options = []
        if mode in {"walking", "driving"} and journey.mode != "Rental car":
            options.append({"label": "Check public transport", "url": directions(start_point, end_point, "transit")})
        elif mode == "transit":
            options.append({"label": "Check taxi or rideshare route", "url": directions(start_point, end_point, "driving")})
        legs.append({
            "from": start_name, "to": end_name, "to_id": right,
            "start": clock_time(leaves), "end": clock_time(leaves + allowance),
            "mode": journey.mode, "distance_km": round(journey.kilometers, 2), "distance_kind": journey.distance_kind,
            "minutes": journey.minutes, "allow_minutes": allowance, "detail": journey.detail,
            "route": route, "options": options,
        })
    return legs


def _excursion_transport(excursion: Listing, stay: LiveStay, day: date) -> dict:
    origin = stay.research.destination.name
    options = []
    if excursion.tour_source:
        options.append({"label": "Tour with transport source", "url": excursion.tour_source.url})
    if excursion.access == "rail":
        mode = "Rail and local transfer"
        detail = "The guide describes rail access. Compare separate rail and local transfers with a group tour that includes transport."
        options.append({"label": "Check rail and shuttle schedules", "url": _search(f"{origin} to {excursion.name} train shuttle {day}")})
    elif excursion.access == "guide" or excursion.tour_source:
        mode = "Guided tour with transport"
        detail = "Operator pickup can simplify this outing. Confirm pickup, return time and admission for your date."
    else:
        mode = "Day-trip transport"
        detail = "Compare transport and timed admission before choosing a rental car or an organized tour."
    options.append({"label": "Compare group tours with pickup", "url": _search(f"{excursion.name} group tour hotel pickup from {origin} {day}")})
    return {"mode": mode, "detail": detail, "options": options}


def _day_payload(day: LiveDay, stay: LiveStay) -> dict:
    excursion = day.excursion
    legs = _local_legs(day, stay)
    excursion_info = None
    if excursion:
        excursion_info = {
            **_listing_payload(excursion), "visit_minutes": excursion.visit_minutes,
            "duration_source": _source(excursion.duration_source) if excursion.duration_source else None,
            "visit_evidence": excursion.visit_evidence,
            "distance_km": round(distance_km(stay.base, excursion.coordinates), 1) if excursion.coordinates else None,
            "transport": _excursion_transport(excursion, stay, day.date),
            "booking": _search(f"{excursion.name} from {stay.research.destination.name} day trip transport official tickets {day.date}"),
        }
    return {
        "date": day.date.isoformat(), "label": day.label if excursion or day.plan.plan.stops else "Free day",
        "mode": day.mode if excursion or day.plan.plan.stops else "Open schedule", "optimizer": day.optimizer,
        "city": stay.research.destination.name, "stay_index": day.stay_index,
        "routing_source": _source(day.routing_source) if day.routing_source else None,
        "warnings": day.warnings, "excursion": excursion_info,
        "free_time": [] if excursion else _free_time(day, stay, legs), "evening": None if excursion else _evening(day, stay),
        "legs": legs,
        "stops": [
            {
                **_listing_payload(day.entries[stop.place_id]), "start": clock_time(stop.start), "end": clock_time(stop.end),
                "id": stop.place_id, "hours": day.hours[stop.place_id], "required": stop.place_id in day.plan.must_do_ids,
                "visit_minutes": stop.end - stop.start,
                "visit_evidence": day.entries[stop.place_id].visit_evidence,
                "duration_source": _source(day.entries[stop.place_id].duration_source) if day.entries[stop.place_id].duration_source else None,
                "tour_source": _source(day.entries[stop.place_id].tour_source) if day.entries[stop.place_id].tour_source else None,
            }
            for stop in day.plan.plan.stops
        ],
    }


def result_payload(trip: LiveTrip) -> dict:
    stays = [_stays_payload(stay, trip.request) for stay in trip.stays]
    scheduled = {(day.stay_index, stop.place_id) for day in trip.days for stop in day.plan.plan.stops}
    scheduled.update((day.stay_index, day.excursion.id) for day in trip.days if day.excursion)
    unplanned = []
    for name, match in _matches(trip.stays, trip.request.must_do).items():
        if match is None:
            unplanned.append({"name": name, "reason": "Could not verify this place in the available sources."})
        elif (match[0], match[1].id) not in scheduled:
            unplanned.append({"name": name, "reason": "Found this place, but the itinerary could not fit it within the trip constraints."})
    nights = max(0, (trip.dates.departure - trip.dates.arrival).days)
    hotel_limit = trip.request.hotel_nightly_usd
    rental_limit = trip.request.rental_total_usd
    covered = {day.date.isoformat() for day in trip.days} | {item["day"] for item in trip.transfers}
    open_days = []
    for offset in range(nights + 1):
        day = trip.dates.arrival + timedelta(days=offset)
        if day.isoformat() in covered or (trip.request.origin and day == trip.dates.arrival):
            continue
        departure = bool(trip.request.origin and day == trip.dates.departure)
        open_days.append({
            "day": day.isoformat(), "label": "Departure day" if departure else "Free day",
            "detail": "Reserved for your return travel." if departure else "No activities were scheduled for this date.",
        })
    return {
        "destination": " → ".join(stay["destination"] for stay in stays),
        "country": " · ".join(dict.fromkeys(stay["country"] for stay in stays)),
        "timezone": trip.research.destination.timezone,
        "origin": trip.request.origin,
        "arrival": trip.dates.arrival.isoformat(), "departure": trip.dates.departure.isoformat(),
        "trip_days": nights + 1, "flexible_dates": not (trip.request.arrival_date and trip.request.departure_date),
        "alternatives": [[a.isoformat(), b.isoformat()] for a, b in trip.dates.alternatives],
        "nights": nights, "base": trip.base_name, "model": trip.model, "checked_at": trip.checked_at,
        "hotel_occupancy": {"adults": trip.request.hotel_adults, "rooms": trip.request.hotel_rooms},
        "unplanned_requested_stops": unplanned,
        "budget": {
            "hotel_nightly_cap": hotel_limit, "hotel_cap": round(hotel_limit * nights, 2) if hotel_limit is not None else None,
            "rental_cap": rental_limit, "quoted_total": None,
        },
        "weather": trip.research.weather, "forecast_checked": trip.research.forecast is not None,
        "hotels": [hotel for stay in stays for hotel in stay["hotels"]],
        "stays": stays, "offers": trip.offers, "transfers": trip.transfers, "changes": trip.changes,
        "open_days": open_days,
        "warnings": trip.warnings, "sources": [_source(source) for source in dict.fromkeys(
            (*trip.route_sources, *(source for stay in trip.stays for source in stay.research.sources))
        )],
        "days": [_day_payload(day, trip.stays[day.stay_index]) for day in trip.days],
    }
