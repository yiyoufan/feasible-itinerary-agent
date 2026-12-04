import bisect
import calendar
import html
import json
import math
import re
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, timedelta
from threading import Lock
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urlsplit
from urllib.request import Request, urlopen

from fia.contracts import RequestError
from fia.live.intake import TripRequest
from fia.live.progress import checkpoint, submit


_AGENT = "FeasibleItineraryAgent/0.2 (https://github.com/yiyoufan/feasible-itinerary-agent)"
_WIKIVOYAGE = "https://en.wikivoyage.org/w/api.php"
_WIKIPEDIA = "https://en.wikipedia.org/w/api.php"
# Public Overpass mirrors, tried in order. A mirror that errors or returns non-JSON is skipped.
_OVERPASS_MIRRORS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)
_PHOTON = "https://photon.komoot.io/"
_GEOCODER = "https://geocoding-api.open-meteo.com/v1/search"
_ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
_FORECAST = "https://api.open-meteo.com/v1/forecast"
_ROUTER = "https://routing.openstreetmap.de"
_ROUTE_LOCK = Lock()
_LAST_ROUTE = 0.0
_PHOTON_LOCK = Lock()
_LAST_LOOKUP = 0.0
_RETRY_DELAYS = (0.6, 1.5)


@dataclass(frozen=True)
class Source:
    label: str
    url: str


@dataclass(frozen=True)
class Destination:
    name: str
    country: str
    latitude: float
    longitude: float
    timezone: str
    source: Source
    country_code: str = ""

    @property
    def coordinates(self) -> tuple[float, float]:
        return self.latitude, self.longitude


@dataclass(frozen=True)
class Listing:
    id: str
    name: str
    category: str
    coordinates: tuple[float, float] | None
    sources: tuple[Source, ...]
    website: str | None = None
    hours: str | None = None
    mapped_hours: str | None = None
    outdoor: bool = False
    budget: bool = False
    airport_code: str | None = None
    visit_minutes: int | None = None
    duration_source: Source | None = None
    cuisine: str | None = None
    visit_evidence: str | None = None
    access: str | None = None
    tour_source: Source | None = None
    aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class MetroLine:
    name: str
    stops: tuple[tuple[str, tuple[float, float]], ...]
    source: Source


@dataclass(frozen=True)
class Research:
    destination: Destination
    places: tuple[Listing, ...]
    hotels: tuple[Listing, ...]
    airport: Listing | None
    transit: tuple[Listing, ...]
    weather: dict | None
    forecast: dict | None
    sources: tuple[Source, ...]
    gaps: tuple[str, ...]
    dining: tuple[Listing, ...] = ()
    excursions: tuple[Listing, ...] = ()
    metro: tuple[MetroLine, ...] = ()


def public_url(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > 2_000:
        return None
    decoded = unquote(value)
    if "{{" in decoded or "}}" in decoded:
        return None
    try:
        url = urlsplit(value.strip())
        if url.scheme in {"https", "http"} and url.hostname and url.username is None:
            return url.geturl()
    except ValueError:
        pass
    return None


def _transient(error: Exception) -> bool:
    """Network failures, timeouts, rate limits and server errors are worth another attempt."""
    if isinstance(error, HTTPError):
        return error.code == 429 or error.code >= 500
    return isinstance(error, (URLError, TimeoutError, ConnectionError))


def _fetch(url: str, timeout: float) -> bytes:
    checkpoint()
    request = Request(url, headers={"User-Agent": _AGENT, "Accept": "application/json"})
    with urlopen(request, timeout=timeout) as response:
        raw = response.read(3_000_001)
    if len(raw) > 3_000_000:
        raise ValueError("Provider response exceeded the size limit.")
    return raw


def _get(endpoint: str, params: dict, timeout: float = 12, retries: int = len(_RETRY_DELAYS)) -> tuple[dict, str]:
    url = endpoint + "?" + urlencode(params) if params else endpoint
    for attempt in range(retries + 1):
        try:
            raw = _fetch(url, timeout)
            break
        except OSError as error:
            if attempt == retries or not _transient(error):
                raise
            time.sleep(_RETRY_DELAYS[min(attempt, len(_RETRY_DELAYS) - 1)])
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Expected a provider JSON object.")
    return data, url


def _overpass(query: str, timeout: float) -> dict:
    """Run a query on the first Overpass mirror that answers with JSON."""
    failure: Exception | None = None
    for mirror in _OVERPASS_MIRRORS:
        try:
            body, _ = _get(mirror, {"data": query}, timeout=timeout, retries=0)
        except (OSError, ValueError) as error:
            failure = error
            continue
        if "elements" in body:
            return body
        failure = ValueError(f"Overpass mirror returned no elements: {body.get('remark', '')[:120]}")
    raise failure or ValueError("No Overpass mirror configured.")


def _destination(request: TripRequest) -> Destination:
    params = {"name": request.city, "count": 5, "language": "en"}
    if request.country_code:
        params["countryCode"] = request.country_code
    try:
        body, url = _get(_GEOCODER, params)
        choices = body.get("results", [])
        if not choices:
            raise RequestError(f"I couldn't locate {request.city}. Try adding its country or region.")
        city = choices[0]
        return Destination(
            city["name"], city.get("country", request.country_code), float(city["latitude"]),
            float(city["longitude"]), city.get("timezone", "UTC"), Source("Open-Meteo geocoding", url),
            city.get("country_code") or request.country_code,
        )
    except RequestError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RequestError("The live destination lookup is unavailable. Please try again.") from error


def _clean(value: str) -> str:
    value = re.sub(r"\[\[(?:[^\]|]+\|)?([^\]]+)\]\]", r"\1", value)
    value = re.sub(r"<!--.*?-->|<[^>]+>|\{\{[^{}]*\}\}", "", value, flags=re.DOTALL)
    return " ".join(html.unescape(value).replace("'''", "").strip().split())


def normalized(text: str) -> str:
    formed = unicodedata.normalize("NFKD", text.casefold())
    return " ".join(re.findall(r"[^\W_]+", "".join(c for c in formed if not unicodedata.combining(c))))


def distance_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    term = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(min(1, term)))


def _coords(latitude, longitude) -> tuple[float, float] | None:
    try:
        pair = float(latitude), float(longitude)
    except (ValueError, TypeError):
        return None
    return pair if abs(pair[0]) <= 90 and abs(pair[1]) <= 180 else None


_TEMPLATE = re.compile(r"\{\{\s*(see|do|eat|sleep|listing|poi|marker)\s*\|", re.IGNORECASE)
_FIELD = re.compile(r"\|\s*([a-z][a-z0-9_ -]*)\s*=", re.IGNORECASE)
_HEADING = re.compile(r"(?m)^={2,5}\s*([^=\n]+?)\s*={2,5}\s*$")
_BRACE = re.compile(r"\{\{|\}\}")
_GUIDE_BULLET = re.compile(r"(?ms)^\*(?![*#:])[ \t]*(.*?)(?=^\*(?![*#:])|\Z)")
_WIKI_LINK = re.compile(r"\[\[([^\]|#:]+)(?:\|[^\]]+)?\]\]")
_VISIT_DURATION = re.compile(r"\b(?:\d+(?:\.\d+)?\s*[-–]\s*)?(\d+(?:\.\d+)?)[\s-]*(hours?|hrs?|h|min(?:ute)?s?)\b", re.I)
_VISIT_CONTEXT = re.compile(r"\b(?:allow|spend|give yourself|set aside|plan (?:on|for)|(?:visit|tour|hike|walk) (?:usually |typically )?(?:takes?|lasts?))\b", re.I)


def guide_source(title: str) -> Source:
    return Source("Wikivoyage", "https://en.wikivoyage.org/wiki/" + quote(title.replace(" ", "_"), safe="/"))


def guide_section(text: str, heading: str) -> str:
    section = re.search(rf"(?ims)^==[ \t]*{re.escape(heading)}[ \t]*==[ \t]*\r?\n(.*?)(?=^==[^=]|\Z)", text)
    return section[1] if section else ""


def guide_entries(section: str) -> list[tuple[str, str]]:
    entries = []
    for bullet in _GUIDE_BULLET.finditer(section):
        link = _WIKI_LINK.search(bullet[1])
        if link:
            description = re.sub(r"^\s*(?:\|[^\n]*?\}\})?\s*[-–—,:]*\s*", "", bullet[1][link.end():])
            entries.append((link[1].strip(), description))
    return entries


def _visit_minutes(text: str) -> int | None:
    text = _clean(text)
    for match in _VISIT_DURATION.finditer(text):
        before = re.split(r"[.!?]", text[max(0, match.start() - 50):match.start()])[-1]
        after = text[match.end():match.end() + 35]
        if not (_VISIT_CONTEXT.search(before) or re.match(r"\s+(?:(?:guided|walking)\s+)?(?:visit|tour|hike)\b", after, re.I)):
            continue
        # Directions and opening times may also contain durations.
        if re.search(r"\b(?:by bus|by train|drive|transfer|queue|ticket office)\b", before + after, re.I):
            continue
        minutes = round(float(match[1]) * (60 if match[2].casefold().startswith("h") else 1))
        if 20 <= minutes <= 8 * 60:
            return minutes
    return None


def _template_fields(text: str, start: int) -> dict[str, str]:
    depth = 1
    for match in _BRACE.finditer(text, start):
        depth += 1 if match[0] == "{{" else -1
        if depth == 0:
            body = text[start - 1:match.start()]
            fields = list(_FIELD.finditer(body))
            return {
                field[1].strip().lower(): body[field.end():fields[index + 1].start() if index + 1 < len(fields) else len(body)].strip()
                for index, field in enumerate(fields)
            }
    return {}


def guide_listings(title: str, text: str) -> list[Listing]:
    source = guide_source(title)
    headings = [(match.start(), match[1].lower()) for match in _HEADING.finditer(text)]
    positions = [position for position, _ in headings]
    result = []
    for match in _TEMPLATE.finditer(text):
        fields = _template_fields(text, match.end())
        name = _clean(fields.get("name", ""))
        if not name or len(name) > 140:
            continue
        section = bisect.bisect_right(positions, match.start())
        heading = headings[section - 1][1] if section else ""
        kind = fields.get("type", match[1]).lower()
        alt = _clean(fields.get("alt", ""))
        code = re.search(r"\{\{\s*iata\s*\|\s*([A-Z]{3})", fields.get("alt", ""), re.I)
        code = code or re.search(r"\b([A-Z]{3})(?:\s+IATA\b|\))", f"{alt} {name}")
        if code is None and re.fullmatch(r"[A-Z]{3}", alt):
            code = re.match(r"[A-Z]{3}", alt)
        if ("airport" in name.casefold() or "aeropuerto" in name.casefold()) and code:
            category = "airport"
        elif kind in {"sleep", "hotel", "hostel"}:
            category = "hotel"
        elif kind in {"eat", "restaurant"} or (kind == "listing" and heading == "eat"):
            category = "dining"
        elif kind in {"see", "do", "attraction"}:
            category = "nature" if re.search(r"\b(national park|nature reserve|biosphere reserve|waterfall|bosque|parque nacional|laguna|canyon|barranca|lake)\b", name, re.I) else "attraction"
        else:
            continue
        point = _coords(fields.get("lat"), fields.get("long", fields.get("lon")))
        visit = _visit_minutes(fields.get("content", "")) if category in {"attraction", "nature"} else None
        result.append(Listing(
            "guide:" + normalized(name), name, category, point, (source,),
            public_url(fields.get("url")), _clean(fields.get("hours", "")) or None,
            outdoor=category == "nature" or bool(re.search(r"\bplaza|park|garden|parque|mirador\b", name, re.I)),
            budget="budget" in heading or "hostel" in name.lower(), airport_code=code[1].upper() if code and category == "airport" else None,
            visit_minutes=visit, duration_source=source if visit else None,
            aliases=(alt,) if alt and len(alt) <= 100 and category in {"attraction", "nature"} else (),
        ))
    return result


def _guide_page(title: str) -> tuple[str, str]:
    body, _ = _get(_WIKIVOYAGE, {
        "action": "query", "titles": title, "prop": "revisions", "rvprop": "content", "rvslots": "main",
        "redirects": 1, "format": "json", "formatversion": 2,
    })
    page = body["query"]["pages"][0]
    return page["title"], page.get("revisions", [{"slots": {"main": {"content": ""}}}])[0]["slots"]["main"]["content"]


def _excursion_listings(title: str, text: str, required: tuple[str, ...]) -> list[Listing]:
    requested = {normalized(name) for name in required}
    possibilities = [
        (name, description) for name, description in guide_entries(guide_section(text, "go next"))
        if normalized(name) in requested or re.search(r"\b(?:day trip|day tour|ruins?|archaeological|national park|waterfalls?)\b", description, re.I)
    ]
    possibilities.sort(key=lambda item: (normalized(item[0]) not in requested,
                                        not bool(re.search(r"\b(?:day trip|train|heritage|famous|world)\b", item[1], re.I))))
    result = []
    for name, description in possibilities[:3]:
        try:
            page, detail = _guide_page(name)
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            continue
        access = guide_section(detail, "get in")
        day_trip = re.search(r"\bday[- ]trips?\b", access, re.I) and normalized(title) in normalized(access)
        direct_reference = re.search(r"\b(?:day trip|day tour)\b", description, re.I)
        if not (day_trip or direct_reference):
            continue
        source = guide_source(page)
        admission = access + guide_section(detail, "fees and permits")
        official = re.search(r"\[(https?://\S+?)\s+[^\]\n]*\bofficial\b[^\]\n]*\]", admission, re.I)
        visit = _visit_minutes(guide_section(detail, "see"))
        coords = re.search(r"\{\{\s*geo\s*\|\s*(-?[\d.]+)\s*\|\s*(-?[\d.]+)", detail, re.I)
        access = None
        if re.search(r"only ways? .*? are by train or on foot|no roads (?:go|lead)|by rail (?:or|from)", _clean(admission), re.I):
            access = "rail"
        elif re.search(r"(?:only|must)\s+(?:enter|visit|go|travel)\s+with a (?:local |licensed )?guide|guided tours? (?:are|is) (?:mandatory|required)", _clean(admission), re.I):
            access = "guide"
        result.append(Listing(
            "excursion:" + normalized(page), page, "excursion", _coords(*coords.groups()) if coords else None, (guide_source(title), source),
            public_url(official[1]) if official else None, outdoor=True,
            visit_minutes=visit, duration_source=source if visit else None, access=access,
        ))
        if not requested or normalized(page) in requested:
            break
    return result


def _guides(city: Destination, required: tuple[str, ...] = ()) -> list[Listing]:
    title, text = _guide_page(city.name)
    if not text or "{{disamb" in text[:250].lower():
        body, _ = _get(_WIKIVOYAGE, {
            "action": "query", "list": "search", "srsearch": f"{city.name} {city.country}", "srlimit": 3, "format": "json",
        })
        options = body.get("query", {}).get("search", [])
        if options:
            title, text = _guide_page(options[0]["title"])
    listings = guide_listings(title, text)
    listings.extend(_excursion_listings(title, text, required))
    if sum(item.category == "attraction" and item.coordinates is not None for item in listings) < 5 or sum(item.category == "hotel" and item.coordinates is not None for item in listings) < 2:
        district_pattern = re.compile(r"\[\[((?:" + re.escape(title) + r")?/[^|#\]]+)")
        lodging = re.search(r"(?ims)^==\s*Sleep\s*==\s*(.*?)(?=^==[^=]|\Z)", text)
        lodging_links = district_pattern.findall(lodging[1]) if lodging else []
        district_links = dict.fromkeys((*lodging_links, *district_pattern.findall(text)))
        for link in list(district_links)[:2]:
            district = title + link if link.startswith("/") else link
            try:
                name, district_text = _guide_page(district)
                listings.extend(guide_listings(name, district_text))
            except (OSError, ValueError, KeyError, TypeError):
                continue
    return listings


def _map_places(city: Destination, include_nature: bool) -> list[Listing]:
    center = f"{city.latitude:.5f},{city.longitude:.5f}"
    query = (
        '[out:json][timeout:7];'
        f'nwr(around:6500,{center})["tourism"~"^(museum|attraction|viewpoint|gallery)$"]["name"];out center 120;'
        f'nwr(around:8500,{center})["tourism"~"^(hotel|hostel|guest_house)$"]["name"];out center 100;'
        f'nwr(around:9000,{center})["railway"~"^(station|halt|tram_stop)$"]["name"];out center 70;'
        f'nwr(around:55000,{center})["aeroway"="aerodrome"]["iata"]["name"];out center 8;'
        f'nwr(around:4500,{center})["amenity"="restaurant"]["name"]["opening_hours"];out center 65;'
    )
    if include_nature:
        query += f'(nwr(around:48000,{center})["leisure"="nature_reserve"]["name"];nwr(around:48000,{center})["waterway"="waterfall"]["name"];);out center 80;'
    body = _overpass(query, timeout=9)
    result = []
    for item in body.get("elements", []):
        tags = item.get("tags", {})
        name = tags.get("name:en") or tags.get("name")
        center = item.get("center", item)
        point = _coords(center.get("lat"), center.get("lon"))
        if not point or not name or tags.get("access") in {"private", "no"} or tags.get("disused") == "yes":
            continue
        how = tags.get("tourism")
        if tags.get("aeroway") == "aerodrome":
            category = "airport"
        elif tags.get("amenity") == "restaurant":
            category = "dining"
        elif tags.get("railway"):
            category = "transit"
        elif how in {"hotel", "hostel", "guest_house"}:
            category = "hotel"
        elif tags.get("leisure") == "nature_reserve" or tags.get("waterway") == "waterfall":
            category = "nature"
        else:
            category = "attraction"
        osm_id = f'{item["type"]}/{item["id"]}'
        sources = (Source("OpenStreetMap", "https://www.openstreetmap.org/" + osm_id),)
        result.append(Listing(
            "osm:" + osm_id, name, category, point, sources,
            public_url(tags.get("contact:website") or tags.get("website")),
            mapped_hours=tags.get("opening_hours"),
            outdoor=category == "nature" or how == "viewpoint", budget=how in {"hostel", "guest_house"},
            airport_code=tags.get("iata"),
            cuisine=tags.get("cuisine", "").replace(";", ", ").replace("_", " ") or None,
            aliases=tuple(dict.fromkeys(value for value in (tags.get("name"), tags.get("name:es"), tags.get("name:en")) if value and value != name)),
        ))
    return result


def _nearby_articles(city: Destination) -> list[Listing]:
    body, _ = _get(_WIKIPEDIA, {
        "action": "query", "list": "geosearch", "gscoord": f"{city.latitude}|{city.longitude}",
        "gsradius": 9500, "gslimit": 60, "format": "json",
    })
    return [Listing(
        f'wiki:{item["pageid"]}', item["title"], "attraction", _coords(item["lat"], item["lon"]),
        (Source("Wikipedia", f'https://en.wikipedia.org/?curid={item["pageid"]}'),),
    ) for item in body.get("query", {}).get("geosearch", [])]


def _airport_article(city: Destination) -> Listing | None:
    body, _ = _get(_WIKIPEDIA, {
        "action": "query", "generator": "search", "gsrsearch": f'intitle:airport "{city.name}"', "gsrlimit": 7,
        "prop": "coordinates|extracts", "exintro": 1, "explaintext": 1, "exlimit": 7, "format": "json", "formatversion": 2,
    })
    found = []
    for page in body.get("query", {}).get("pages", []):
        if "airport" not in page.get("title", "").lower() or not page.get("coordinates"):
            continue
        coords = page["coordinates"][0]
        point = _coords(coords["lat"], coords["lon"])
        if not point or distance_km(point, city.coordinates) > 75:
            continue
        code = re.search(r"\bIATA\s*:\s*([A-Z]{3})\b", page.get("extract", ""))
        if code:
            found.append(Listing(
                f'wiki:{page["pageid"]}', page["title"], "airport", point,
                (Source("Wikipedia coordinates", f'https://en.wikipedia.org/?curid={page["pageid"]}'),), airport_code=code[1],
            ))
    return min(found, key=lambda p: ("international" not in p.name.lower(), distance_km(p.coordinates, city.coordinates)), default=None)


def _photon(endpoint: str, params: dict) -> dict:
    global _LAST_LOOKUP
    with _PHOTON_LOCK:
        wait = 1.0 - (time.monotonic() - _LAST_LOOKUP)
        if wait > 0:
            time.sleep(wait)
        _LAST_LOOKUP = time.monotonic()
    body, _ = _get(_PHOTON + endpoint, params, timeout=6)
    return body


def _photon_places(body: dict, category: str, center: tuple[float, float], radius: float) -> list[Listing]:
    found = []
    for feature in body.get("features", []):
        props = feature.get("properties", {})
        name = props.get("name", "")
        osm_type = {"N": "node", "W": "way", "R": "relation"}.get(props.get("osm_type"))
        coords = feature.get("geometry", {}).get("coordinates", [])
        location = _coords(coords[1], coords[0]) if len(coords) >= 2 else None
        if not location or not name or not osm_type or not props.get("osm_id"):
            continue
        if distance_km(center, location) > radius:
            continue
        osm_id = f'{osm_type}/{props["osm_id"]}'
        source = Source("OpenStreetMap via Photon", "https://www.openstreetmap.org/" + osm_id)
        found.append(Listing("osm:" + osm_id, name, category, location, (source,), budget=props.get("osm_value") in {"hostel", "guest_house"}))
    return found


def _map_lookup(city: Destination, listing: Listing) -> Listing | None:
    point = listing.coordinates or city.coordinates
    body = _photon("api/", {"q": listing.name, "lat": point[0], "lon": point[1], "zoom": 11, "limit": 5})
    if listing.id.startswith("lookup:"):
        # A same-name shop or restaurant does not establish the location of a requested attraction.
        features = []
        for feature in body.get("features", []):
            props = feature.get("properties", {})
            tag, value = props.get("osm_key"), props.get("osm_value")
            if (tag == "historic" or tag == "tourism" and value in {"museum", "gallery", "attraction", "viewpoint", "artwork", "zoo"}
                    or tag == "leisure" and value in {"park", "garden", "nature_reserve"}
                    or tag == "amenity" and value in {"place_of_worship", "theatre", "arts_centre", "marketplace", "library"}):
                features.append(feature)
        body = {"features": features}
    for candidate in _photon_places(body, listing.category, point, 2 if listing.coordinates else 22):
        if normalized(candidate.name) == normalized(listing.name):
            return replace(listing, coordinates=listing.coordinates or candidate.coordinates,
                           sources=tuple(dict.fromkeys((*listing.sources, *candidate.sources))))
    return None


def _nearby_map_type(city: Destination, category: str, tag: str) -> list[Listing]:
    body = _photon("reverse", {"lat": city.latitude, "lon": city.longitude, "radius": 8, "osm_tag": tag, "limit": 12})
    return _photon_places(body, category, city.coordinates, 8)


_PHOTON_FALLBACK = (
    ("tourism:museum", "attraction", 8), ("tourism:attraction", "attraction", 8), ("tourism:viewpoint", "attraction", 8),
    ("tourism:hotel", "hotel", 8), ("tourism:guest_house", "hotel", 8), ("railway:station", "transit", 8),
    ("amenity:restaurant", "dining", 6),
)


def _photon_map_places(city: Destination, include_nature: bool) -> list[Listing]:
    """Nearby OpenStreetMap places from Photon, used when every Overpass mirror fails. Has no opening hours."""
    tags = _PHOTON_FALLBACK + ((("leisure:nature_reserve", "nature", 48), ("waterway:waterfall", "nature", 48)) if include_nature else ())
    result = []
    for tag, category, radius in tags:
        try:
            body = _photon("reverse", {"lat": city.latitude, "lon": city.longitude, "radius": radius, "osm_tag": tag, "limit": 15})
        except (OSError, ValueError):
            continue
        for place in _photon_places(body, category, city.coordinates, radius):
            result.append(replace(place, outdoor=category == "nature" or tag == "tourism:viewpoint"))
    if not result:
        raise ValueError("Photon returned no nearby places.")
    return result


def _corroborate(city: Destination, venues: list[Listing], request: TripRequest) -> list[Listing]:
    wanted = {normalized(item) for item in request.must_do}
    candidates = [p for p in venues if p.category == "hotel" and len(p.sources) == 1]
    candidates.sort(key=lambda item: (
        "hostel" in item.name.lower(), not item.budget, not item.website, distance_km(item.coordinates, city.coordinates),
    ))
    extra = [p for p in venues if p.category in {"attraction", "nature"} and len(p.sources) == 1]
    extra.sort(key=lambda item: (normalized(item.name) not in wanted, distance_km(item.coordinates, city.coordinates)))
    updates = {}
    for candidate in (*candidates[:2], *extra[:2]):
        try:
            checked = _map_lookup(city, candidate)
        except (OSError, ValueError, TypeError):
            break
        if checked:
            updates[candidate.id] = checked
    confirmed = [updates.get(p.id, p) for p in venues]
    known = {normalized(p.name) for p in venues if p.category in {"attraction", "nature", "dining"}}
    for name in [value for value in request.must_do if normalized(value) not in known][:4]:
        candidate = Listing("lookup:" + normalized(name), name, "attraction", None, ())
        try:
            match = _map_lookup(city, candidate)
        except (OSError, ValueError, TypeError):
            break
        if match:
            confirmed.append(match)
    return confirmed


def _location_name(name: str) -> str:
    return normalized(name.split(" (")[0])


def _find_match(listing: Listing, candidates: list[Listing]) -> Listing | None:
    names = {_location_name(name) for name in (listing.name, *listing.aliases)}
    for item in candidates:
        other = {_location_name(name) for name in (item.name, *item.aliases)}
        alias = listing.airport_code and listing.airport_code == item.airport_code
        if alias or (names & other and (listing.coordinates is None or item.coordinates is None or distance_km(listing.coordinates, item.coordinates) < 1.0)):
            return item
    return None


def merge_listings(guides: list[Listing], mapped: list[Listing], articles: list[Listing]) -> list[Listing]:
    result = []
    for entry in guides:
        prior = _find_match(entry, result)
        if prior is not None and prior.coordinates is not None:
            continue
        point = _find_match(entry, mapped)
        article = _find_match(entry, articles) if entry.category == "attraction" else None
        sources = tuple(dict.fromkeys((*entry.sources, *(point.sources if point else ()), *(article.sources if article else ()))))
        coords = point.coordinates if point else entry.coordinates or (article.coordinates if article else None)
        result.append(replace(
            entry, coordinates=coords, sources=sources,
            website=(point.website if point else None) or entry.website,
            mapped_hours=point.mapped_hours if point else None,
            cuisine=(point.cuisine if point else None) or entry.cuisine,
            aliases=tuple(dict.fromkeys((*entry.aliases, *((point.name, *point.aliases) if point else ())))),
        ))

    for entry in mapped:
        if _find_match(entry, result) is not None:
            continue
        article = _find_match(entry, articles) if entry.category == "attraction" else None
        result.append(replace(entry, sources=entry.sources + article.sources) if article else entry)
    for entry in articles:
        if re.search(r"museum|cathedral|palace|park|plaza|theatre|landmark|museo|catedral|monument|basilica", entry.name, re.I) and _find_match(entry, result) is None:
            result.append(entry)
    unique = {}
    for entry in result:
        if entry.coordinates and entry.id not in unique:
            unique[entry.id] = entry
    return list(unique.values())


def _history(city: Destination, month: int, today: date) -> tuple[dict, Source]:
    last_year = today.year - 1
    params = {
        "latitude": city.latitude, "longitude": city.longitude, "timezone": city.timezone,
        "start_date": f"{last_year - 4}-{month:02d}-01",
        "end_date": f"{last_year}-{month:02d}-{calendar.monthrange(last_year, month)[1]:02d}",
        "daily": "temperature_2m_max,temperature_2m_min,precipitation_sum",
    }
    body, url = _get(_ARCHIVE, params, timeout=16)
    daily = body["daily"]
    rows = [
        (high, low, rain) for day, high, low, rain in zip(daily["time"], daily["temperature_2m_max"], daily["temperature_2m_min"], daily["precipitation_sum"])
        if int(day[5:7]) == month and all(isinstance(x, (float, int)) for x in (high, low, rain))
    ]
    if not rows:
        raise ValueError("No historical days returned.")
    return {
        "first_year": last_year - 4, "last_year": last_year, "month": month,
        "avg_high_c": round(sum(high for high, _, _ in rows) / len(rows), 1),
        "avg_low_c": round(sum(low for _, low, _ in rows) / len(rows), 1),
        "wet_day_percent": round(sum(rain >= 1 for _, _, rain in rows) * 100 / len(rows)), "days": len(rows),
    }, Source("Open-Meteo historical archive", url)


def weather_forecast(city: Destination, start: date, end: date) -> tuple[dict, Source]:
    body, url = _get(_FORECAST, {
        "latitude": city.latitude, "longitude": city.longitude, "timezone": city.timezone,
        "start_date": start.isoformat(), "end_date": end.isoformat(),
        "hourly": "precipitation_probability,precipitation",
    })
    hourly = body["hourly"]
    return {
        day: [int(timestamp[11:13]) for timestamp, probability, rain in zip(hourly["time"], hourly["precipitation_probability"], hourly["precipitation"])
              if timestamp.startswith(day) and ((probability or 0) >= 65 or (rain or 0) >= 1)]
        for day in sorted({timestamp[:10] for timestamp in hourly["time"]})
    }, Source("Open-Meteo hourly forecast", url)


def _map_places_with_fallback(city: Destination, include_nature: bool, gaps: list[str]) -> list[Listing]:
    try:
        return _map_places(city, include_nature)
    except (OSError, ValueError, KeyError, TypeError):
        places = _photon_map_places(city, include_nature)
        gaps.append("Overpass was unavailable, so OpenStreetMap places came from Photon without opening hours.")
        return places


def _metro_lines(city: Destination) -> tuple[MetroLine, ...]:
    center = f"{city.latitude:.5f},{city.longitude:.5f}"
    query = ('[out:json][timeout:5];'
             f'relation(around:9000,{center})["type"="route"]["route"~"^(subway|light_rail|monorail)$"]->.routes;'
             '.routes out body 36;node(r.routes);out body 950;')
    elements = _overpass(query, timeout=6).get("elements", [])
    nodes = {item["id"]: item for item in elements if item.get("type") == "node" and "id" in item}
    lines = []
    for item in elements:
        if item.get("type") != "relation" or "id" not in item:
            continue
        tags = item.get("tags", {})
        if tags.get("state") in {"proposed", "construction"} or tags.get("disused") == "yes":
            continue
        stops = []
        for member in item.get("members", []):
            if member.get("type") != "node" or member.get("role") not in {"stop", "stop_entry_only", "stop_exit_only", "platform"}:
                continue
            node = nodes.get(member.get("ref"), {})
            point = _coords(node.get("lat"), node.get("lon"))
            name = node.get("tags", {}).get("name")
            if point and name and (not stops or distance_km(point, stops[-1][1]) > 0.06):
                # Entry-only and exit-only boardings need a timetable-aware router.
                if member.get("role") in {"stop_entry_only", "stop_exit_only"}:
                    continue
                stops.append((name, point))
        if len(stops) >= 2:
            label = tags.get("ref") or tags.get("name") or "Mapped rail line"
            lines.append(MetroLine(label, tuple(stops), Source("OpenStreetMap metro route", f'https://www.openstreetmap.org/relation/{item["id"]}')))
    return tuple(lines)


def research_trip(request: TripRequest, start: date, end: date, today: date) -> Research:
    city = _destination(request)
    gaps = []
    sources = [city.source]
    with ThreadPoolExecutor(max_workers=5) as pool:
        guide_future = submit(pool, _guides, city, request.must_do)
        map_future = submit(pool, _map_places_with_fallback, city, request.nature_day, gaps)
        wiki_future = submit(pool, _nearby_articles, city)
        weather_future = submit(pool, _history, city, start.month, today)
        forecast_future = submit(pool, weather_forecast, city, start, end) if today <= start <= end <= today + timedelta(days=15) else None
        rows = []
        for label, future in (("Wikivoyage", guide_future), ("OpenStreetMap place search", map_future), ("Wikipedia location check", wiki_future)):
            try:
                listings = future.result()
            except (OSError, ValueError, KeyError, TypeError, IndexError):
                listings = []
                gaps.append(f"{label} was unavailable during this search.")
            rows.append(listings)
        try:
            weather, source = weather_future.result()
            sources.append(source)
        except (OSError, ValueError, KeyError, TypeError):
            weather = None
            gaps.append("The historical weather archive was unavailable.")
        forecast = None
        if forecast_future:
            try:
                forecast, source = forecast_future.result()
                sources.append(source)
            except (OSError, ValueError, KeyError, TypeError):
                gaps.append("The hourly forecast was unavailable.")

    excursions = tuple(place for place in rows[0] if place.category == "excursion")
    venues = merge_listings(*rows)
    if sum(place.category == "hotel" for place in venues) < 2:
        try:
            venues = merge_listings(venues, _nearby_map_type(city, "hotel", "tourism:hotel"), [])
        except (OSError, ValueError, TypeError):
            gaps.append("The independent hotel lookup was unavailable.")
    if request.hotel_near_transit and not any(p.category == "transit" for p in venues):
        try:
            venues.extend(_nearby_map_type(city, "transit", "railway:station"))
        except (OSError, ValueError, TypeError):
            gaps.append("Mapped transit stops could not be checked.")
    if sum(place.category == "dining" for place in venues) < 3:
        try:
            venues = merge_listings(venues, _nearby_map_type(city, "dining", "amenity:restaurant"), [])
        except (OSError, ValueError, TypeError):
            gaps.append("The independent dinner lookup was unavailable.")
    venues = _corroborate(city, venues, request)
    airports = [p for p in venues if p.category == "airport" and p.airport_code and p.coordinates]
    if request.origin and not airports:
        try:
            airport = _airport_article(city)
        except (OSError, ValueError, KeyError, TypeError):
            airport = None
        if airport:
            airports.append(airport)
    airports.sort(key=lambda p: ("international" not in p.name.lower() and "internacional" not in p.name.lower(), distance_km(city.coordinates, p.coordinates)))
    transit = tuple(p for p in venues if p.category == "transit")
    metro = ()
    if len(transit) >= 2:
        try:
            metro = _metro_lines(city)
        except (OSError, ValueError, KeyError, TypeError):
            gaps.append("Mapped metro lines could not be checked. Transit directions are still available for comparison.")
    return Research(
        city, tuple(p for p in venues if p.category in {"attraction", "nature"}),
        tuple(p for p in venues if p.category == "hotel"), airports[0] if airports else None,
        transit, weather, forecast, tuple(sources), tuple(gaps),
        tuple(p for p in venues if p.category == "dining"), excursions, metro,
    )


class RouteTimes(dict):
    def __init__(self, minutes: dict[str, dict[str, int]], kilometers: dict[str, dict[str, float]] | None = None) -> None:
        super().__init__(minutes)
        self.kilometers = kilometers or {}


def route_matrix(points: dict[str, tuple[float, float]], *, driving: bool) -> tuple[dict[str, dict[str, int]], Source | None]:
    global _LAST_ROUTE
    ids = list(points)
    coords = ";".join(f"{lon:.5f},{lat:.5f}" for lat, lon in points.values())
    profile = "car" if driving else "foot"
    endpoint = f"{_ROUTER}/routed-{profile}/table/v1/driving/{coords}"
    try:
        with _ROUTE_LOCK:
            wait = 1.05 - (time.monotonic() - _LAST_ROUTE)
            if wait > 0:
                time.sleep(wait)
            _LAST_ROUTE = time.monotonic()
            try:
                body, url = _get(endpoint, {"annotations": "duration,distance"}, timeout=12)
            except HTTPError as error:
                if error.code != 400:
                    raise
                body, url = _get(endpoint, {"annotations": "duration"}, timeout=12)
        rows = body["durations"]
        if len(rows) != len(ids) or any(len(row) != len(ids) for row in rows):
            raise ValueError("Incomplete route matrix")
        minutes = {
            place_id: {other: math.ceil(seconds / 60) if seconds is not None else 24 * 60 for other, seconds in zip(ids, row, strict=True)}
            for place_id, row in zip(ids, rows, strict=True)
        }
        distances = body.get("distances")
        kilometers = None
        if isinstance(distances, list) and len(distances) == len(ids) and all(len(row) == len(ids) for row in distances):
            kilometers = {place_id: {other: meters / 1000 for other, meters in zip(ids, row, strict=True) if meters is not None}
                          for place_id, row in zip(ids, distances, strict=True)}
        return RouteTimes(minutes, kilometers), Source(f"OSRM {profile} routes · OpenStreetMap", url)
    except (OSError, ValueError, KeyError, TypeError):
        speed = 32 if driving else 4
        return {
            place_id: {other: math.ceil(distance_km(point, target) * 1.45 * 60 / speed) for other, target in points.items()}
            for place_id, point in points.items()
        }, None
