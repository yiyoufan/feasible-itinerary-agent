import ipaddress
import json
import re
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from http.client import HTTPSConnection, HTTPException
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit

from fia.llm.parley import ParleySettings, chat_completion
from fia.live.progress import checkpoint, submit
from fia.live.research import Destination, Listing, Source, _WIKIVOYAGE, _clean, _fetch, _get, guide_source, normalized, public_url


_PROMPT = Path(__file__).resolve().parents[1] / "llm" / "prompts" / "visit.md"
_SEARCH = "https://lite.duckduckgo.com/lite/"
_WEB_READER = "https://r.jina.ai/"
_RESULT = re.compile(
    r'''<a\b([^>]*\bclass\s*=\s*["'][^"']*result-link[^"']*["'][^>]*)>(.*?)</a>'''
    r'''|<td\b([^>]*\bclass\s*=\s*["'][^"']*result-snippet[^"']*["'][^>]*)>(.*?)</td>''', re.I | re.S,
)
_WORDS = {"one": 1, "an": 1, "a": 1, "un": 1, "una": 1, "two": 2, "dos": 2, "three": 3, "tres": 3,
          "four": 4, "cuatro": 4, "five": 5, "cinco": 5, "six": 6, "seis": 6}
_AMOUNT = rf"(?:\d+(?:[.,]\d+)?|{'|'.join(_WORDS)})"
_TIME = re.compile(rf"\b(?:(?P<low>{_AMOUNT})\s*(?:[-–]|a|to|y)\s*)?(?P<value>{_AMOUNT})"
                   r"[\s-]*(?P<unit>hours?|hrs?|h|horas?|minutos?|minutes?|min)\b", re.I)
_CLOCK_DURATION = re.compile(r"\b([1-8]):([0-5]\d)\s*(?:horas?|hours?|hrs?)\b", re.I)
_VISIT = re.compile(r"\b(?:visits?|visita[sr]?|tours?|recorridos?|dura(?:ción|tion)?|allow|spend|dedic\w+|plan on|takes?|pace|explor\w+|hikes?)\b", re.I)
_OTHER_TIME = re.compile(r"\b(?:last (?:admission|entry)|últim[oa] (?:ingreso|entrada)|antes del cierre|before clos|transfer time|by bus|by train|duración del viaje|queue|fila)\b", re.I)
_PICKUP = re.compile(r"\b(?:hotel pick[ -]?up|transport(?:ation)? included|includes? (?:hotel |round.trip )?(?:pickup|transport)|recogida en|recojo en|transporte incluido)\b", re.I)
_SPANISH = frozenset("AR BO CL CO CR CU DO EC ES GT HN MX NI PA PE PY SV UY VE".split())


@dataclass(frozen=True)
class Evidence:
    source: Source
    text: str
    operator: bool = False


def _number(value: str) -> float:
    return _WORDS[value.casefold()] if value.casefold() in _WORDS else float(value.replace(",", "."))


def _values(text: str) -> set[int]:
    minutes = {int(match[1]) * 60 + int(match[2]) for match in _CLOCK_DURATION.finditer(text)}
    if re.search(r"\b(?:hora y media|an hour and a half|one and a half hours?)\b", text, re.I):
        minutes.add(90)
    if re.search(r"\b(?:half an hour|media hora)\b", text, re.I):
        minutes.add(30)
    text = _CLOCK_DURATION.sub(" ", text)
    combined_until = 0
    for match in _TIME.finditer(text):
        if match.start() < combined_until:
            continue
        trailing = text[match.end():]
        hour = match["unit"].casefold().startswith("h")
        if hour and re.match(r"\s+(?:before|antes)\b", trailing, re.I):
            continue
        length = round(_number(match["value"]) * (60 if hour else 1))
        extra = re.match(r"\s+(?:(?:and|y)\s+)?(?:(\d{1,2})\s+(?:minutes?|minutos?)|(?:media|a half)\b)", trailing, re.I) if hour else None
        if extra:
            length += int(extra[1]) if extra[1] else 30
            combined_until = match.end() + extra.end()
        minutes.add(length)
        if match["low"]:
            minutes.add(round(_number(match["low"]) * (60 if hour else 1)))
    return {value for value in minutes if 15 <= value <= 480}


def _duration_lines(text: str) -> list[str]:
    return [line.strip() for line in re.split(r"(?<=[.!?])\s+|\n", text)
            if _VISIT.search(line) and not _OTHER_TIME.search(line) and _values(line) and len(line.strip()) <= 550]


def _search_results(query: str) -> list[tuple[Source, str]]:
    raw = _fetch(_SEARCH + "?" + urlencode({"q": query}), 7).decode("utf-8", "replace")
    found = []
    link = None
    for match in _RESULT.finditer(raw):
        attrs, caption, cell_attrs, cell_text = match.groups()
        if attrs and "result-link" in attrs:
            href = re.search(r'''\bhref\s*=\s*(["'])(.*?)\1''', attrs, re.I | re.S)
            link = None
            if href:
                url = urljoin(_SEARCH, _clean(href[2]))
                parsed = urlsplit(url)
                if parsed.hostname in {"duckduckgo.com", "lite.duckduckgo.com"}:
                    url = parse_qs(parsed.query).get("uddg", [""])[0]
                url = public_url(url)
                if url:
                    link = Source(_clean(caption)[:100] or "Web search result", url)
        elif cell_attrs and "result-snippet" in cell_attrs and link:
            found.append((link, _clean(cell_text)[:620]))
            link = None
    return found[:10]


def _public_address(host: str, port: int) -> str:
    candidates = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [candidate[4][0] for candidate in candidates]
    if not addresses or any(not ipaddress.ip_address(address).is_global for address in addresses):
        raise ValueError("Expected a public operator website.")
    return next((item for item in addresses if ":" not in item), addresses[0])


class _PublicConnection(HTTPSConnection):
    def connect(self) -> None:
        # Pin the checked address for this request while retaining TLS hostname verification.
        address = _public_address(self.host, self.port)
        with socket.create_connection((address, self.port), self.timeout) as connection:
            self.sock = self._context.wrap_socket(connection, server_hostname=self.host)


def _get_public_page(url: str) -> tuple[str, str | None]:
    checkpoint()
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.port not in (None, 443):
        return "", None
    connection = _PublicConnection(parsed.hostname, timeout=5)
    try:
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        connection.request("GET", path, headers={"User-Agent": "FeasibleItineraryAgent/0.2 (travel planning prototype)"})
        with connection.getresponse() as response:
            if response.status in {301, 302, 303, 307, 308} and response.getheader("Location"):
                target = urljoin(url, response.getheader("Location"))
                return "", target if _domain(target) == _domain(url) else None
            if response.status != 200 or "html" not in response.getheader("Content-Type", ""):
                return "", None
            return response.read(900_000).decode("utf-8", "replace"), None
    finally:
        connection.close()


def _operator_text(url: str) -> list[str]:
    for _ in range(3):
        content, redirect = _get_public_page(url)
        if redirect is None:
            break
        url = redirect
    content = re.sub(r"<(?:script|style|nav|footer)\b[^>]*>.*?</(?:script|style|nav|footer)>", " ", content, flags=re.I | re.S)
    parts = re.split(r"</(?:p|li|h[1-6]|tr|div|br)\s*>", content, flags=re.I)
    return [text for part in parts for text in _duration_lines(_clean(part))][:6]


def _domain(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _evidence(city: Destination, listing: Listing) -> tuple[list[Evidence], Source | None]:
    spanish = city.country_code in _SPANISH or city.country.casefold() in {"colombia", "peru", "mexico"}
    terms = "duración visita recorrido cuánto dura" if spanish else "recommended visit duration how long to spend"
    if listing.category in {"excursion", "nature"}:
        terms = "excursión guiada transporte hotel duración" if spanish else "day trip guided tour duration hotel pickup"
    try:
        results = _search_results(f"{listing.name} {city.name} {terms}"[:360])
    except (OSError, ValueError, HTTPException):
        results = []
    names = tuple(normalized(value) for value in (listing.name, *listing.aliases) if normalized(value))
    official = _domain(listing.website) if listing.website else ""
    evidence = []
    tour = None
    for source, snippet in results:
        if not any(name in normalized(f"{source.label} {snippet}") for name in names):
            continue
        operator = bool(official and _domain(source.url) == official)
        evidence.extend(Evidence(source, line, operator) for line in _duration_lines(snippet)[:2])
        if listing.category in {"excursion", "nature"} and tour is None and _PICKUP.search(snippet):
            tour = source

    if listing.website and not any(item.operator for item in evidence):
        direct = [source for source, _ in results if _domain(source.url) == official and source.url != listing.website]
        direct.append(Source(f"{listing.name} visitor information", listing.website))
        for source in direct[:2]:
            try:
                texts = _operator_text(source.url)
            except (OSError, ValueError, HTTPException):
                continue
            if texts:
                evidence.extend(Evidence(source, line, True) for line in texts)
                break

        if not any(item.operator for item in evidence) and listing.website.startswith("https://"):
            try:
                parsed = urlsplit(listing.website)
                if parsed.hostname and parsed.username is None and parsed.port in (None, 443):
                    _public_address(parsed.hostname, 443)
                    readable = _fetch(_WEB_READER + listing.website.split("#", 1)[0], 7).decode("utf-8", "replace")
                    evidence.extend(Evidence(direct[-1], line, True) for line in _duration_lines(readable)[:4])
            except (OSError, ValueError, HTTPException):
                pass

    if not evidence:
        try:
            body, _ = _get(_WIKIVOYAGE, {"action": "query", "list": "search", "srsearch": f'"{listing.name}" (hours OR minutes)',
                                        "srlimit": 3, "format": "json"}, timeout=5, retries=0)
            for row in body.get("query", {}).get("search", []):
                snippet = _clean(row.get("snippet", ""))
                if any(name in normalized(f"{row['title']} {snippet}") for name in names):
                    evidence.extend(Evidence(guide_source(row["title"]), line) for line in _duration_lines(snippet))
        except (OSError, ValueError, KeyError, TypeError):
            pass
    evidence = sorted(dict.fromkeys(evidence), key=lambda item: not item.operator)
    return evidence[:4], tour


def _choose_duration(listing: Listing, excerpts: list[Evidence], answer: object) -> Listing:
    if not isinstance(answer, dict):
        return listing
    index, minutes, quote = answer.get("source"), answer.get("minutes"), answer.get("evidence")
    if type(index) is not int or not 1 <= index <= len(excerpts) or type(minutes) is not int or not isinstance(quote, str):
        return listing
    cited = excerpts[index - 1]
    quote = " ".join(quote.split())
    if 6 <= len(quote) <= 220 and len(quote.split()) <= 25 and quote.casefold() in cited.text.casefold() and minutes in _values(quote):
        return replace(listing, visit_minutes=minutes, duration_source=cited.source, visit_evidence=quote)
    return listing


def research_visits(items: dict[tuple[str, str], tuple[Destination, Listing]], settings: ParleySettings) -> dict[tuple[str, str], Listing]:
    if not items:
        return {}
    with ThreadPoolExecutor(max_workers=5) as pool:
        pending = {key: submit(pool, _evidence, *item) for key, item in items.items()}
        results = {key: task.result() for key, task in pending.items()}
    places = {key: replace(item, tour_source=results[key][1] or item.tour_source) for key, (_, item) in items.items()}
    found = [(key, excerpts) for key, (excerpts, _) in results.items() if excerpts]
    if not found:
        return places
    try:
        prompt = _PROMPT.read_text(encoding="utf-8")
    except OSError:
        return places
    for start in range(0, len(found), 10):
        batch = found[start:start + 10]
        payload = json.dumps({"visits": [
            {"id": i, "name": places[key].name, "city": items[key][0].name, "category": places[key].category,
             "excerpts": [{"source": position, "title": evidence.source.label, "operator": evidence.operator, "text": evidence.text}
                          for position, evidence in enumerate(excerpts, 1)]}
            for i, (key, excerpts) in enumerate(batch, 1)
        ]}, ensure_ascii=False)
        try:
            reply = chat_completion(settings, prompt, payload)
        except (OSError, ValueError):
            continue
        answers = reply.get("visits", []) if isinstance(reply, dict) else []
        if not isinstance(answers, list):
            continue
        for answer in answers:
            if isinstance(answer, dict) and type(answer.get("id")) is int and 1 <= answer["id"] <= len(batch):
                key, excerpts = batch[answer["id"] - 1]
                places[key] = _choose_duration(places[key], excerpts, answer)
    return places
