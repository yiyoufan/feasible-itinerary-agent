import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fia.contracts import ClosureEvent, DemoClock, Interval, Plan, Place, RequestError, Stop, VerifiedPlan, clock_time
from fia.data import TripData
from fia.llm.parley import ParleyParser, ParleySettings
from fia.live.intake import TripDates, TripRequest, interpret_trip, select_dates
from fia.live.optimizer import optimize_day
from fia.live.research import Listing, Research, Source, distance_km, nearby_attractions, normalized, research_trip, route_matrix, weather_forecast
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


@dataclass(frozen=True)
class LiveTrip:
    request: TripRequest
    dates: TripDates
    research: Research
    days: tuple[LiveDay, ...]
    hotels: tuple[Listing, ...]
    base_name: str
    transfers: tuple[dict, ...]
    offers: tuple[dict, ...]
    warnings: tuple[str, ...]
    checked_at: str
    model: str
    changes: tuple[dict, ...] = ()


_WEEKDAYS = {day: i for i, day in enumerate(("mo", "tu", "we", "th", "fr", "sa", "su"))}
_DAY_TOKEN = r"(?:Mon(?:day)?|Tue(?:s(?:day)?)?|Wed(?:nesday)?|Thu(?:rs(?:day)?)?|Fri(?:day)?|Sat(?:urday)?|Sun(?:day)?|Mo|Tu|We|Th|Fr|Sa|Su)"
_CLOCK = r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?"
_RULE = re.compile(rf"^(?:(Daily|{_DAY_TOKEN}(?:\s*-\s*{_DAY_TOKEN})?)\s+)?{_CLOCK}\s*-\s*{_CLOCK}$", re.I)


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
        match = _RULE.fullmatch(rule)
        if not match:
            return None
        weekdays, h1, m1, p1, h2, m2, p2 = match.groups()
        if not ((m1 and m2) or (p1 and p2)):
            return None
        start, end = _minutes(h1, m1, p1), _minutes(h2, m2, p2)
        if start is None or end is None or end <= start:
            return None
        if weekdays and weekdays.lower() != "daily":
            first, _, last = weekdays.lower().partition("-")
            low = _WEEKDAYS[first.strip()[:2]]
            high = _WEEKDAYS[last.strip()[:2]] if last else low
            if (day.weekday() - low) % 7 > (high - low) % 7:
                continue
        result.append(Interval(start, end))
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


def _day_trip(day: date, label: str, candidates: tuple[Listing, ...], required: frozenset[str],
              research: Research, base: tuple[float, float], driving: bool) -> LiveDay:
    bounds = Interval(9 * 60, 18 * 60)
    place_records = {}
    hours = {}
    for listing in candidates:
        windows, label_hours = _listing_hours(listing, day, bounds)
        hours[listing.id] = label_hours
        duration = 100 if listing.category == "nature" else 60
        place_records[listing.id] = Place(listing.id, listing.name, research.destination.name, duration, {day: windows}, (), listing.outdoor)
    points = {"base": base, **{item.id: item.coordinates for item in candidates}}
    travel, route_source = route_matrix(points, driving=driving) if candidates else ({"base": {"base": 0}}, None)
    rainy = tuple(Interval(hour * 60, (hour + 1) * 60) for hour in (research.forecast or {}).get(day.isoformat(), ()))
    data = TripData(
        research.destination.name, research.destination.timezone, {day: bounds}, place_records, "base", travel,
        {day: rainy}, DemoClock(day, bounds.start), "", "", "",
    )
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
        warnings.append("No schedule could be built for this day from the available stops and constraints.")
    return LiveDay(day, label, "Drive" if driving else "Walk", data, VerifiedPlan(plan, required),
                   {item.id: item for item in candidates}, hours, route_source, optimizer, tuple(warnings))


def _matches(research: Research, required: tuple[str, ...]) -> tuple[list[Listing], list[str]]:
    matches, missing = [], []
    for name in required:
        normalized_name = normalized(name)
        exact = [p for p in research.places if normalized(p.name) == normalized_name]
        close = [p for p in research.places if len(normalized_name) >= 7 and f" {normalized_name} " in f" {normalized(p.name)} "]
        options = exact or close
        if len(options) == 1:
            matches.append(options[0])
        else:
            missing.append(name)
    return list(dict.fromkeys(matches)), missing


def _search(text: str) -> str:
    return "https://www.google.com/search?" + urlencode({"q": text})


def booking_url(name: str, trip: LiveTrip) -> str:
    return "https://www.booking.com/searchresults.html?" + urlencode({
        "ss": f"{name}, {trip.research.destination.name}", "checkin": trip.dates.arrival.isoformat(),
        "checkout": trip.dates.departure.isoformat(), "group_adults": 1, "no_rooms": 1,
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


def make_plan(request: TripRequest, dates: TripDates, research: Research, model: str) -> LiveTrip:
    center = research.destination.coordinates
    hotels = _hotel_options(research, request)
    base = hotels[0].coordinates if hotels else center
    required, missing = _matches(research, request.must_do)
    warnings = [*research.gaps, *(f'Required stop "{name}" needs a confirmed location.' for name in missing)]
    if not research.forecast:
        warnings.append("Weather for the trip dates is unconfirmed. Historical weather is seasonal context only.")
    if not hotels:
        warnings.append("The live sources returned no mapped hotel. Routes use the city center as a provisional base.")
    nature = sorted((p for p in research.places if p.category == "nature" and 5 <= distance_km(center, p.coordinates) <= 85),
                    key=lambda p: (not any(s.label == "Wikivoyage" for s in p.sources), distance_km(center, p.coordinates)))
    landmarks = sorted(
        (p for p in research.places if p.category != "nature" and distance_km(center, p.coordinates) < 20),
        key=lambda p: (
            not any(source.label == "Wikivoyage" for source in p.sources),
            -(len(p.sources) + bool(p.hours or p.mapped_hours)),
            -sum(normalized(interest).rstrip("s") in normalized(p.name) for interest in request.interests),
            distance_km(center, p.coordinates),
        ),
    )
    if request.nature_day and not nature:
        warnings.append("No sufficiently sourced nature stop outside the city was found. The nature day needs a destination.")
    is_nature = lambda index: request.nature_day and index == len(dates.activity_days) - 1
    city_days = [index for index in range(len(dates.activity_days)) if not is_nature(index)]
    assignments = {index: [] for index in range(len(dates.activity_days))}
    city_required = 0
    for item in required:
        if request.nature_day and (item.category == "nature" or not city_days):
            index = len(dates.activity_days) - 1
        else:
            index = city_days[city_required % len(city_days)]
            city_required += 1
        assignments[index].append(item)

    occupied = {item.id for item in required}
    days = []
    for index, day in enumerate(dates.activity_days):
        outdoor = is_nature(index)
        selected = assignments[index]
        required_ids = frozenset(item.id for item in selected)
        capacity = max(1 if outdoor else 5, len(selected))
        for item in nature if outdoor else landmarks:
            if len(selected) >= capacity:
                break
            if item.id not in occupied:
                occupied.add(item.id)
                selected.append(item)
        driving = outdoor and request.rental_car
        days.append(_day_trip(day, "Nature day" if outdoor else "City day", tuple(selected), required_ids, research, base, driving))
    offers = []
    name = research.destination.name
    if request.origin:
        destination = research.airport.airport_code if research.airport else name
        offers.append({"label": "Compare round-trip flights", "url": _search(
            f"flights {request.origin} to {destination} {dates.arrival.isoformat()} return {dates.departure.isoformat()}"
        ), "status": "Confirm arrival back home on your return date and the total fare"})
    if request.rental_car:
        pickup = next((day.date for day in days if day.mode == "Drive"), dates.arrival)
        return_day = dates.departure if request.airport_car_return else pickup
        destination = (research.airport.name if research.airport else f"{name} airport") if request.airport_car_return else name
        offers.append({"label": "Compare rental cars", "url": _search(
            f"car rental {name} pickup {pickup.isoformat()} return {destination} {return_day.isoformat()}"
        ), "status": "Confirm taxes, insurance, hours and drop-off fees"})
    return LiveTrip(
        request, dates, research, tuple(days), hotels, hotels[0].name if hotels else f"{name} city center",
        _anchor(request, dates, research, base), tuple(offers), tuple(warnings), datetime.now().astimezone().isoformat(timespec="seconds"), model,
    )


def plan_live(text: str, settings: ParleySettings, today: date | None = None) -> LiveTrip:
    today = today or date.today()
    request = interpret_trip(text, settings, today)
    dates = select_dates(request, today)
    return make_plan(request, dates, research_trip(request, dates.arrival, dates.departure, today), settings.model)


def _closure_target(trip: LiveTrip, day: date, name: str) -> Stop:
    key = normalized(name)
    candidates = [
        (stop, normalized(item.entries[stop.place_id].name))
        for item in trip.days for stop in item.plan.plan.stops
    ]
    matches = [stop for stop, listing_name in candidates if key == listing_name]
    if not matches and len(key) >= 7:
        matches = [stop for stop, listing_name in candidates if f" {key} " in f" {listing_name} "]
    selected = [stop for stop in matches if stop.day == day]
    if len(selected) == 1:
        return selected[0]
    if not selected and len(matches) == 1:
        raise RequestError(f"That stop is scheduled on {matches[0].day.isoformat()}. Select that activity day for the repair.")
    raise RequestError("Which stop is closed? Use the name shown in the itinerary for the selected day.")


def _preview_live_closure(trip: LiveTrip, current: LiveDay, closed: Stop, data: TripData,
                          base: tuple[float, float]) -> tuple[LiveDay, dict]:
    original = current.entries[closed.place_id]
    closed_place = replace(data.places[closed.place_id], hours={**data.places[closed.place_id].hours, closed.day: ()})
    data = replace(data, places={**data.places, closed.place_id: closed_place})
    removal = ItineraryTools(data).preview_closure(current.plan, closed.place_id)
    driving = current.mode == "Drive"
    radius = 12 if driving else 2.5
    warnings = list(current.warnings)
    try:
        nearby = nearby_attractions(original.coordinates, radius, include_nature=driving)
    except (OSError, ValueError, KeyError, TypeError):
        nearby = []
        warnings.append("The nearby map search was unavailable. Checked available places from the trip research.")
    scheduled = {normalized(day.entries[stop.place_id].name) for day in trip.days for stop in day.plan.plan.stops}
    unavailable = {normalized(place.name) for place in data.places.values() if not place.hours.get(closed.day)}
    candidates = {}
    for listing in (*trip.research.places, *nearby):
        name = normalized(listing.name)
        if name in scheduled or name in unavailable or listing.coordinates is None:
            continue
        distance = distance_km(original.coordinates, listing.coordinates)
        if distance > radius:
            continue
        windows, label = _listing_hours(listing, closed.day, data.days[closed.day])
        if not windows or "unconfirmed" in label:
            continue
        place = Place(listing.id, listing.name, data.city, 100 if listing.category == "nature" else 60,
                      {closed.day: windows}, (), listing.outdoor)
        candidates.setdefault(name, (distance, listing, place, label))
    shortlist = sorted(candidates.values(), key=lambda option: (option[1].category != original.category, option[0]))[:12]
    change = {"kind": "closure", "day": closed.day.isoformat(), "name": original.name, "closed_id": closed.place_id,
              "before": f"{clock_time(closed.start)}–{clock_time(closed.end)}", "after": "Open time"}
    if shortlist:
        points = {data.origin_id: base, **{item.id: item.coordinates for item in current.entries.values()}}
        points.update({item.id: item.coordinates for _, item, _, _ in shortlist})
        routes, source = route_matrix(points, driving=driving)
        for distance, listing, place, label in shortlist:
            # Keep the saved travel times for untouched legs, even if the route provider has changed.
            travel = {key: {**row, place.id: routes[key][place.id]} for key, row in data.travel.items()}
            travel[place.id] = {key: routes[place.id][key] for key in travel}
            candidate_data = replace(data, places={**data.places, place.id: place}, travel=travel)
            repaired = ItineraryTools(candidate_data).preview_replacement(current.plan, closed, place)
            if repaired is None:
                continue
            stop = next(stop for stop in repaired.plan.stops if stop.place_id == place.id)
            change.update(replacement=listing.name, replacement_id=listing.id, after=f"{clock_time(stop.start)}–{clock_time(stop.end)}",
                          distance_km=round(distance, 2), route_estimated=source is None)
            if source is None:
                warnings.append("The replacement transfers use rough estimates. Check the route before you leave.")
            return replace(current, data=candidate_data, plan=repaired, entries={**current.entries, place.id: listing},
                           hours={**current.hours, place.id: label}, routing_source=source or current.routing_source,
                           warnings=tuple(dict.fromkeys(warnings))), change
    warnings.append("No nearby replacement with known hours fit between the saved visits. The preview leaves the time open.")
    return replace(current, data=data, plan=removal, warnings=tuple(dict.fromkeys(warnings))), change


def repair_live(trip: LiveTrip, day: date, text: str, settings: ParleySettings) -> LiveTrip:
    current = next((item for item in trip.days if item.date == day), None)
    if current is None:
        raise RequestError("Select an activity day in this trip.")
    if not 0 < len(text.strip()) <= 200:
        raise RequestError("Describe the delay in 200 characters or fewer.")
    reported = ParleyParser(settings).repair_event(text)
    event = _closure_target(trip, day, reported.place) if isinstance(reported, ClosureEvent) else reported
    try:
        now = datetime.now(ZoneInfo(trip.research.destination.timezone))
    except ZoneInfoNotFoundError:
        now = datetime.now()
    if day < now.date():
        raise RequestError("Choose today or a future activity day to preview a repair.")
    clock = DemoClock(day, now.hour * 60 + now.minute) if day == now.date() else current.data.clock
    base = trip.hotels[0].coordinates if trip.hotels else trip.research.destination.coordinates
    warnings = list(current.warnings)
    research = trip.research
    rain = current.data.rain
    if now.date() <= day <= now.date() + timedelta(days=15):
        try:
            forecast, source = weather_forecast(research.destination, day, day)
            rain = {day: tuple(Interval(hour * 60, (hour + 1) * 60) for hour in forecast.get(day.isoformat(), ()))}
            research = replace(research, forecast={**(research.forecast or {}), **forecast}, sources=tuple(dict.fromkeys((*research.sources, source))))
        except (OSError, ValueError, KeyError, TypeError):
            warnings.append("The hourly forecast could not be refreshed for this preview.")
    live_data = replace(current.data, clock=clock, rain=rain)
    if isinstance(event, Stop):
        refreshed, change = _preview_live_closure(trip, replace(current, warnings=tuple(warnings)), event, live_data, base)
        changes = (change,)
    else:
        points = {"base": base, **{key: item.coordinates for key, item in current.entries.items()}}
        travel, route_source = route_matrix(points, driving=current.mode == "Drive")
        if route_source is None:
            travel, route_source = current.data.travel, current.routing_source
            warnings.append("Route refresh was unavailable. This preview uses the saved travel times.")
        live_data = replace(live_data, travel=travel)
        repaired = ItineraryTools(live_data).preview_delay(current.plan, event)
        changes = tuple({
            "name": current.entries[item.before.place_id].name, "day": day.isoformat(),
            "before": clock_time(item.before.start), "after": clock_time(item.after.start),
        } for item in repaired.changes)
        refreshed = replace(current, data=live_data, plan=repaired, routing_source=route_source, warnings=tuple(dict.fromkeys(warnings)))
    days = tuple(refreshed if item.date == day else item for item in trip.days)
    return replace(trip, days=days, research=research, changes=changes, checked_at=datetime.now().astimezone().isoformat(timespec="seconds"))


def _source(source: Source) -> dict:
    return {"label": source.label, "url": source.url}


def _map_link(listing: Listing) -> str:
    for source in listing.sources:
        if source.label == "OpenStreetMap":
            return source.url
    lat, lon = listing.coordinates
    return f"https://www.openstreetmap.org/?mlat={lat}&mlon={lon}#map=17/{lat}/{lon}"


def result_payload(trip: LiveTrip) -> dict:
    def listing(item: Listing) -> dict:
        return {"name": item.name, "website": item.website, "map": _map_link(item), "sources": [_source(s) for s in item.sources]}

    hotels = []
    for hotel in trip.hotels:
        transit = min(trip.research.transit, key=lambda stop: distance_km(hotel.coordinates, stop.coordinates), default=None)
        proximity = f"{round(distance_km(hotel.coordinates, transit.coordinates) * 1000)} m straight-line to {transit.name}" if transit else None
        hotels.append({**listing(hotel), "rates": booking_url(hotel.name, trip), "transit": proximity,
                       "transit_map": _map_link(transit) if transit else None, "budget_listing": hotel.budget})

    nights = max(0, (trip.dates.departure - trip.dates.arrival).days)
    hotel_limit = trip.request.hotel_nightly_usd
    rental_limit = trip.request.rental_total_usd
    return {
        "destination": trip.research.destination.name,
        "country": trip.research.destination.country,
        "timezone": trip.research.destination.timezone,
        "arrival": trip.dates.arrival.isoformat(), "departure": trip.dates.departure.isoformat(),
        "alternatives": [[a.isoformat(), b.isoformat()] for a, b in trip.dates.alternatives],
        "nights": nights, "base": trip.base_name, "model": trip.model, "checked_at": trip.checked_at,
        "budget": {
            "hotel_nightly_cap": hotel_limit, "hotel_cap": round(hotel_limit * nights, 2) if hotel_limit is not None else None,
            "rental_cap": rental_limit, "quoted_total": None,
        },
        "weather": trip.research.weather, "forecast_checked": trip.research.forecast is not None,
        "hotels": hotels, "offers": trip.offers, "transfers": trip.transfers, "changes": trip.changes,
        "warnings": trip.warnings, "sources": [_source(source) for source in trip.research.sources],
        "days": [
            {
                "date": day.date.isoformat(), "label": day.label, "mode": day.mode, "optimizer": day.optimizer,
                "route_source": _source(day.routing_source) if day.routing_source else None,
                "warnings": day.warnings,
                "stops": [
                    {
                        **listing(day.entries[stop.place_id]), "id": stop.place_id, "start": clock_time(stop.start), "end": clock_time(stop.end),
                        "hours": day.hours[stop.place_id], "required": stop.place_id in day.plan.must_do_ids,
                    }
                    for stop in day.plan.plan.stops
                ],
            }
            for day in trip.days
        ],
    }
