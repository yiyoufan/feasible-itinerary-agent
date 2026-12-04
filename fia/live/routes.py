import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from fia.contracts import RequestError
from fia.llm.parley import ParleySettings, chat_completion
from fia.live.intake import RoutePlace, TripClarification, TripDates, TripRequest
from fia.live.progress import checkpoint, submit
from fia.live.research import Source, _clean, _guide_page, guide_entries, guide_section, guide_source, normalized


_PROMPT = Path(__file__).resolve().parents[1] / "llm" / "prompts" / "route.md"


@dataclass(frozen=True)
class StayDates:
    city: RoutePlace
    checkin: date
    checkout: date
    activity_days: tuple[date, ...]


@dataclass(frozen=True)
class CountryGuide:
    source: Source
    cities: tuple[tuple[RoutePlace, str], ...]
    context: str


def _country_guide(country: RoutePlace, neighbors: tuple[RoutePlace, ...]) -> CountryGuide:
    title, text = _guide_page(country.name)
    entries = guide_section(text, "cities") or guide_section(text, "cities and towns") or guide_section(text, "towns")
    candidates = tuple(dict.fromkeys(
        (RoutePlace(name.split(" (")[0], country.country_code), _clean(description)[:300])
        for name, description in guide_entries(entries)
    ))
    region_section = guide_section(text, "regions")
    region_descriptions = re.findall(r"(?im)^\s*\|\s*region\d+description\s*=\s*([^\n]+)", region_section)
    regions = _clean(" ".join(region_descriptions) or region_section)[:1_400]
    arrival = guide_section(text, "get in")
    neighbors = tuple(normalized(place.name) for place in neighbors if place != country)
    connections = [_clean(line) for line in arrival.splitlines() if any(name in normalized(line) for name in neighbors)]
    return CountryGuide(guide_source(title), candidates[:14], f"{regions}\n{' '.join(connections)[:1_400]}")


def _same_place(left: RoutePlace, right: RoutePlace) -> bool:
    return normalized(left.name) == normalized(right.name) and (
        not left.country_code or not right.country_code or left.country_code == right.country_code
    )


def discover_route(request: TripRequest, settings: ParleySettings, *, country_bases: int | None = None) -> tuple[tuple[RoutePlace, ...], tuple[Source, ...]]:
    explicit = request.cities or (() if request.countries else (RoutePlace(request.city, request.country_code),))
    route = list(explicit)
    sources = []
    if request.countries:
        total_days = request.trip_days or request.activity_days + (2 if request.origin else 0)
        if request.arrival_date and request.departure_date:
            total_days = (request.departure_date - request.arrival_date).days + 1
        needs = []
        for country in request.countries:
            supplied = sum(city.country_code == country.country_code for city in explicit)
            count = country_bases if country_bases is not None else (2 if len(request.countries) == 1 and total_days >= 7 else 1)
            if supplied < count:
                needs.append((country, count - supplied, supplied))
        checkpoint("research")
        with ThreadPoolExecutor(max_workers=3) as pool:
            tasks = [(country, count, supplied, submit(pool, _country_guide, country, request.countries))
                     for country, count, supplied in needs]
            groups, candidates, contexts = [], {}, []
            for country, count, supplied, work in tasks:
                try:
                    guide = work.result()
                except (OSError, ValueError, KeyError, TypeError, IndexError):
                    guide = None
                choices = [item for item in guide.cities if not any(_same_place(item[0], city) for city in explicit)] if guide else []
                if not choices:
                    if not supplied:
                        raise TripClarification("destination", f"I couldn't find city candidates in the live guide for {country.name}. Which city there would you like to visit?")
                    continue
                ids = []
                for city, description in choices:
                    if any(_same_place(city, item[0]) for item in candidates.values()):
                        continue
                    index = len(candidates) + 1
                    candidates[index] = city, description
                    ids.append(index)
                if ids:
                    groups.append({"country": country.name, "count": min(count, len(ids)), "ids": ids})
                sources.append(guide.source)
                contexts.append({"country": country.name, "text": guide.context})
        if groups:
            payload = json.dumps({
                "days": total_days, "origin": request.origin, "countries": groups, "guide_context": contexts,
                "requested_cities": [city.name for city in explicit], "preferences": request.interests,
                "requested_attractions": request.must_do,
                "candidates": [{"id": key, "name": city.name, "country_code": city.country_code, "description": description}
                               for key, (city, description) in candidates.items()],
            }, ensure_ascii=False)
            try:
                result = chat_completion(settings, _PROMPT.read_text(encoding="utf-8"), payload)
                ids = result.get("city_ids") if isinstance(result, dict) else None
            except (OSError, ValueError):
                ids = None
            offset = 0
            for group in groups:
                possible = group["ids"]
                count = group["count"]
                selected = ids[offset:offset + count] if isinstance(ids, list) else []
                if len(selected) != count or any(type(key) is not int or key not in possible for key in selected) or len(set(selected)) != count:
                    def priority(key: int) -> tuple[bool, bool, bool, int]:
                        description = candidates[key][1].casefold()
                        return (not any(normalized(place) in normalized(description) for place in request.must_do),
                                not bool(re.search(r"^the (?:administrative )?capital\b", description)),
                                not bool(re.search(r"most visited|gateway|tourist city|second largest", description)), key)

                    selected = sorted(possible, key=priority)[:count]
                route.extend(candidates[key][0] for key in selected)
                offset += count
    if not route:
        raise RequestError("Choose at least one city for this trip.")
    last = request.return_city or (route[0] if request.return_to_first_city else None)
    if last and not _same_place(route[-1], last):
        route.append(next((city for city in route if _same_place(city, last)), last))
    return tuple(route), tuple(dict.fromkeys(sources))


def split_stays(route: tuple[RoutePlace, ...], dates: TripDates) -> tuple[StayDates, ...]:
    sightseeing_days, remainder = divmod(len(dates.activity_days) - len(route) + 1, len(route))
    if sightseeing_days < 1:
        raise RequestError("This route needs one activity day in each city and a day between cities.")
    stays = []
    index = 0
    checkin = dates.arrival
    for position, city in enumerate(route):
        end = index + sightseeing_days + (position < remainder)
        checkout = dates.activity_days[end] if position + 1 < len(route) else dates.departure
        stays.append(StayDates(city, checkin, checkout, dates.activity_days[index:end]))
        checkin, index = checkout, end + 1
    return tuple(stays)
