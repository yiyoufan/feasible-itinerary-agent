import json
from dataclasses import dataclass, replace
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fia.contracts import RequestError
from fia.llm.outputs import ChangeReview, change_review
from fia.llm.parley import ParleySettings, chat_completion
from fia.live.intake import RoutePlace, _route_place
from fia.live.planner import LiveDay, LiveTrip, _plan_stay, enrich_visits, is_nature, plan_route
from fia.live.progress import checkpoint
from fia.live.research import normalized, research_trip
from fia.live.routes import discover_route


_PROMPT = Path(__file__).resolve().parents[1] / "llm" / "prompts" / "revision.md"
_QUESTIONS = {
    "stay": "Name the city or country to replace and where you'd like to go instead.",
    "day": "Choose an activity day and say whether you'd like a city day or a nature day.",
    "multiple": "Preview one revision at a time. You can make another edit from the resulting draft.",
    "unsupported": "Try replacing a city or country, or changing a selected activity day between city sights and nature.",
}


@dataclass(frozen=True)
class RouteRevision:
    positions: tuple[int, ...]
    replacement: RoutePlace
    country: bool


@dataclass(frozen=True)
class DayRevision:
    day: date
    theme: str
    transport: str | None
    place: str | None


def read_revision(
    trip: LiveTrip | None, text: str, settings: ParleySettings, selected: str | None, comparison: dict,
) -> RouteRevision | DayRevision | ChangeReview:
    if not 0 < len(text.strip()) <= 2_000:
        raise RequestError("Describe the revision in 2,000 characters or fewer.")
    stays, countries, days = [], {}, {}
    if trip:
        for index, stay in enumerate(trip.stays, 1):
            destination = stay.research.destination
            stays.append({"stay": index, "city": destination.name, "country": destination.country,
                          "checkin": stay.dates.checkin.isoformat(), "checkout": stay.dates.checkout.isoformat()})
            countries.setdefault(destination.country, []).append(index - 1)
        days = {(item.date - trip.dates.arrival).days + 1: item for item in trip.days}
    payload = json.dumps({
        "text": text, "selected_day": selected, "stays": stays, "comparison": comparison,
        "countries": [{"country": index, "name": country} for index, country in enumerate(countries, 1)],
        "days": [{"day": key, "date": item.date.isoformat(), "theme": item.label, "city": item.data.city,
                  "stops": [item.entries[stop.place_id].name for stop in item.plan.plan.stops]}
                 for key, item in days.items()],
    }, ensure_ascii=False)
    try:
        reply = chat_completion(settings, _PROMPT.read_text(encoding="utf-8"), payload)
    except RequestError:
        raise
    except (OSError, ValueError) as error:
        raise RequestError("Parley could not interpret the revision. Try again.") from error
    if not isinstance(reply, dict):
        raise RequestError("Parley returned an invalid revision. Try again.")
    review = change_review(reply, text)
    if review is not None:
        return review
    if trip is None:
        raise RequestError("Build an itinerary before revising it.")
    kind = reply.get("type")
    if kind in ("replace_city", "replace_country"):
        country = kind == "replace_country"
        positions = list(countries.values()) if country else [(index,) for index in range(len(stays))]
        choice = reply.get("country" if country else "stay")
        if type(choice) is not int or not 1 <= choice <= len(positions):
            raise RequestError(_QUESTIONS["stay"])
        replacement = _route_place(reply.get("replacement"), text)
        if country and not replacement.country_code:
            raise RequestError(_QUESTIONS["stay"])
        return RouteRevision(tuple(positions[choice - 1]), replacement, country)
    if kind == "change_day":
        number, theme = reply.get("day"), reply.get("theme")
        item = days.get(number) if type(number) is int else None
        if item is None or theme not in ("nature", "city") or (selected is not None and item.date.isoformat() != selected):
            raise RequestError(_QUESTIONS["day"])
        transport, place = reply.get("transport"), reply.get("place")
        if not isinstance(place, str) or not normalized(place) or normalized(place) not in normalized(text):
            place = None
        return DayRevision(item.date, theme, transport if transport in ("tour", "rental") else None, place)
    reason = reply.get("reason")
    raise RequestError(_QUESTIONS.get(reason, _QUESTIONS["unsupported"]) if isinstance(reason, str) else _QUESTIONS["unsupported"])


def _revise_route(trip: LiveTrip, revision: RouteRevision, settings: ParleySettings, today: date) -> LiveTrip:
    if trip.dates.arrival < today:
        raise RequestError("This trip has started. Select a future activity day to revise within the current route.")
    positions = frozenset(revision.positions)
    old_route = tuple(stay.dates.city for stay in trip.stays)
    first = revision.positions[0]
    request = trip.request
    total_days = (trip.dates.departure - trip.dates.arrival).days + 1
    if revision.country:
        if normalized(trip.stays[first].research.destination.country) == normalized(revision.replacement.name):
            raise RequestError("Choose a different country for this revision.")
        count = len({old_route[index] for index in positions})
        selection = replace(request, countries=(revision.replacement,), cities=(), trip_days=total_days,
                            arrival_date=None, departure_date=None, return_city=None, return_to_first_city=False)
        replacements, sources = discover_route(selection, settings, country_bases=count)
    else:
        if normalized(old_route[first].name) == normalized(revision.replacement.name):
            raise RequestError("Choose a different city for this revision.")
        replacements, sources = (revision.replacement,), ()
    route = tuple(place for index, city in enumerate(old_route)
                  for place in (replacements if index == first else () if index in positions else (city,)))
    if request.return_to_first_city and old_route[-1] == old_route[0] and route[-1] != route[0]:
        route += (route[0],)
    if any(normalized(a.name) == normalized(b.name) and (not a.country_code or not b.country_code or a.country_code == b.country_code)
           for a, b in zip(route, route[1:])):
        raise RequestError("That replacement duplicates an adjacent city. Choose a different base for this stop.")

    displaced = {normalized(place.name) for index in positions for place in (
        *trip.stays[index].research.places, *trip.stays[index].research.excursions,
    )}
    request = replace(request, city=route[0].name, country_code=route[0].country_code, cities=route, countries=(),
                      return_city=None, trip_days=total_days,
                      must_do=tuple(place for place in request.must_do if normalized(place) not in displaced))
    return plan_route(request, route, settings, today, sources, previous=trip)


def _revise_day(trip: LiveTrip, revision: DayRevision, settings: ParleySettings, today: date) -> LiveTrip:
    current = next(item for item in trip.days if item.date == revision.day)
    stay = trip.stays[current.stay_index]
    try:
        now = datetime.now(ZoneInfo(stay.research.destination.timezone))
    except ZoneInfoNotFoundError:
        now = datetime.now()
    if current.date < now.date() or (current.date == now.date() and (current.excursion or any(
        stop.start <= now.hour * 60 + now.minute for stop in current.plan.plan.stops
    ))):
        raise RequestError("Choose a future activity day or use the repair form for a change during today's visits.")
    if any(stop.pinned for stop in current.plan.plan.stops) or (current.excursion and any(
        normalized(name) == normalized(current.excursion.name) for name in trip.request.must_do
    )):
        raise RequestError("This activity day contains a fixed or required visit. Choose a different day to change its theme.")

    nature = revision.theme == "nature"
    city = stay.research.destination
    request = replace(trip.request, city=city.name, country_code=city.country_code, nature_day=nature,
                      rental_car=(revision.transport == "rental" or (revision.transport is None and trip.request.rental_car)))
    required = [current.entries[stop.place_id] for stop in current.plan.plan.stops if stop.place_id in current.plan.must_do_ids]
    wanted = normalized(revision.place or "")
    original = stay.research
    research = original
    known = (*research.places, *research.excursions)
    checkpoint("research")
    if (nature and not any(is_nature(place) for place in known)) or (wanted and not any(wanted in normalized(place.name) for place in known)):
        local_request = replace(request, must_do=(revision.place,) if revision.place else ())
        fresh = research_trip(local_request, current.date, current.date, today)
        places = {place.id: place for place in (*fresh.places, *original.places)}
        excursions = {place.id: place for place in (*fresh.excursions, *original.excursions)}
        research = replace(original, places=tuple(places.values()), excursions=tuple(excursions.values()),
                           metro=fresh.metro or original.metro, forecast={**(original.forecast or {}), **(fresh.forecast or {})} or None,
                           sources=tuple(dict.fromkeys((*original.sources, *fresh.sources))))

    trip_stay = replace(stay, research=research)
    local_stay = replace(trip_stay, dates=replace(stay.dates, activity_days=(current.date,)))
    visited = {stop.place_id for item in trip.days if item.date != current.date and item.data.city == city.name for stop in item.plan.plan.stops}
    visited.update(item.excursion.id for item in trip.days if item.date != current.date and item.data.city == city.name and item.excursion)
    if wanted:
        exact = [place for place in (*research.places, *research.excursions) if normalized(place.name) == wanted]
        if len({place.id for place in exact}) != 1:
            raise RequestError(f'I could not confirm "{revision.place}" as a unique visit from {city.name}.')
        if exact[0].id in visited:
            raise RequestError(f'{exact[0].name} is already scheduled on another day. Choose a different visit for this revision.')
        required.append(exact[0])
    excursion = next((place for place in required if place.category == "excursion"), None)
    if nature and revision.transport == "tour" and excursion is None:
        excursion = next((place for place in research.excursions if place.id not in visited), None)
        if excursion is None:
            raise RequestError(f"No sourced full-day excursion was found from {city.name}. Try a nature day using local transport.")
        required.append(excursion)
    if excursion and any(place.category != "excursion" for place in required):
        raise RequestError("A full-day excursion would crowd out a required visit. Choose another day for the excursion.")
    if nature and not excursion and not any(is_nature(place) for place in research.places):
        raise RequestError(f"No mapped nature visit could be confirmed from {city.name} for this date.")

    checkpoint("schedule")
    planned, warnings = _plan_stay(local_stay, current.stay_index, request, list(dict.fromkeys(required)),
                                  nature and not excursion, visited, nearby_nature=True)
    revised: LiveDay = planned[0]
    stop_ids = {stop.place_id for stop in revised.plan.plan.stops}
    if not revised.excursion and (not stop_ids or any(place.id not in stop_ids for place in required)):
        raise RequestError("The revised day could not fit the visits, opening hours and travel buffers. Try another day or activity.")
    revised = replace(revised, warnings=(*revised.warnings, *warnings))
    days = tuple(revised if item.date == current.date else item for item in trip.days)
    stays = tuple(trip_stay if i == current.stay_index else item for i, item in enumerate(trip.stays))
    proposal = replace(trip, days=days, stays=stays, changes=(), checked_at=datetime.now().astimezone().isoformat(timespec="seconds"))
    researched = enrich_visits(proposal, settings, frozenset({current.date}))
    verified = next(item for item in researched.days if item.date == current.date)
    if not verified.excursion and not verified.plan.plan.stops:
        raise RequestError("The published visit lengths leave too little time for this revision. Choose a different day or activity.")
    if nature and not verified.excursion and not any(is_nature(verified.entries[stop.place_id]) for stop in verified.plan.plan.stops):
        raise RequestError("A nature visit could not fit around the required stops and travel time. Try another day.")
    return researched


def apply_revision(trip: LiveTrip, revision: RouteRevision | DayRevision, settings: ParleySettings, today: date) -> LiveTrip:
    if isinstance(revision, RouteRevision):
        return _revise_route(trip, revision, settings, today)
    return _revise_day(trip, revision, settings, today)
