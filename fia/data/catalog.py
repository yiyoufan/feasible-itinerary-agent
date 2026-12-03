import re
import unicodedata
from collections.abc import Mapping
from difflib import SequenceMatcher
from urllib.parse import parse_qs, unquote_plus, urlsplit

from fia.contracts import ClarificationRequired, Place


def _maps_name(entry: str) -> str:
    if not entry.startswith(("https://", "http://")):
        return entry
    try:
        url = urlsplit(entry)
        if url.hostname not in {"google.com", "www.google.com", "maps.google.com"}:
            return entry
    except ValueError:
        return entry

    query = parse_qs(url.query)
    for key in ("query", "q"):
        if key in query:
            return query[key][0]
    if url.path.startswith("/maps/place/"):
        return unquote_plus(url.path.removeprefix("/maps/place/").split("/", 1)[0])
    return entry


def _normalize(text: str) -> str:
    folded = unicodedata.normalize("NFKD", text.casefold())
    unaccented = "".join(char for char in folded if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", unaccented))


class Catalog:
    def __init__(self, places: Mapping[str, Place]) -> None:
        self.places = places
        self.names = {
            place.id: tuple(map(_normalize, (place.name, *place.aliases)))
            for place in places.values()
        }

    def resolve(self, entry: str, confirmed_id: str | None) -> Place | None:
        name = _normalize(_maps_name(entry))
        exact = tuple(place_id for place_id, names in self.names.items() if name in names)
        if len(exact) == 1:
            return self.places[exact[0]]

        candidates = exact or self._suggest(name)
        if not candidates:
            return None
        if confirmed_id in candidates:
            return self.places[confirmed_id]
        raise ClarificationRequired(entry, tuple(self.places[place_id] for place_id in candidates))

    def _suggest(self, name: str) -> tuple[str, ...]:
        if len(name) < 4:
            return ()
        scores = [
            (max(SequenceMatcher(None, name, alias).ratio() for alias in names), place_id)
            for place_id, names in self.names.items()
        ]
        ranked = sorted(scores, key=lambda item: (-item[0], self.places[item[1]].name))
        return tuple(place_id for score, place_id in ranked[:3] if score >= 0.70)
