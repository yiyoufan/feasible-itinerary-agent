"""Parley Chat Completions transport and itinerary input parser."""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from fia.contracts import ClosureEvent, DelayEvent, RequestError
from fia.llm import outputs
from fia.live.progress import checkpoint


_PROMPTS = Path(__file__).with_name("prompts")
_SETTINGS = ("PARLEY_BASE_URL", "PARLEY_API_KEY", "PARLEY_MODEL")
_TIMEOUT_SECONDS = 15
_MAX_RESPONSE_BYTES = 1_048_576
_HTTP_ERRORS = {
    401: "Parley rejected the API key. Check PARLEY_API_KEY in .env.",
    403: "Parley denied access. Check your account's access to the configured model.",
    404: "Parley could not find the endpoint or model. Check PARLEY_BASE_URL and PARLEY_MODEL in .env.",
    429: "Parley rate-limited the request. Check your API account limits and try again.",
}


class _NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_HTTP = build_opener(_NoRedirects())


def _read_settings_file(path: Path) -> dict[str, str]:
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeError) as error:
        raise ValueError(f"Could not read {path.name} as a UTF-8 settings file.") from error

    settings = {}
    for line in lines:
        name, separator, value = line.strip().removeprefix("export ").partition("=")
        name = name.strip()
        if separator and name in _SETTINGS:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
                value = value[1:-1]
            settings[name] = value.strip()
    return settings


@dataclass(frozen=True)
class ParleySettings:
    base_url: str
    api_key: str = field(repr=False)
    model: str

    @classmethod
    def from_environment(cls, env_file: Path | None = None) -> "ParleySettings":
        environment = {name: os.environ.get(name, "").strip() for name in _SETTINGS}
        file_settings = _read_settings_file(env_file) if env_file and not all(environment.values()) else {}
        values = [environment[name] or file_settings.get(name, "") for name in _SETTINGS]
        missing = [name for name, value in zip(_SETTINGS, values) if not value]
        if missing:
            location = f"{env_file.name} or the server environment" if env_file else "the server environment"
            raise ValueError(f"Set {', '.join(missing)} in {location}.")
        settings = cls(*values)
        _chat_url(settings.base_url)
        return settings


# A transport sends instructions and user data separately and returns the model's decoded JSON.
ParleyTransport = Callable[[ParleySettings, str, str], object]


def _chat_url(base_url: str) -> str:
    try:
        base = urlsplit(base_url)
    except ValueError as error:
        raise RequestError("Use the HTTPS Parley base URL for PARLEY_BASE_URL.") from error
    if base.scheme != "https" or not base.hostname or base.username is not None or base.query or base.fragment:
        raise RequestError("Use the HTTPS Parley base URL for PARLEY_BASE_URL.")
    return base_url.rstrip("/") + "/chat/completions"


def chat_completion(settings: ParleySettings, instructions: str, user_data: str) -> object:
    checkpoint()
    payload = {
        "model": settings.model,
        "messages": [
            {"role": "system", "content": instructions},
            {"role": "user", "content": user_data},
        ],
    }
    request = Request(
        _chat_url(settings.base_url),
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {settings.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with _HTTP.open(request, timeout=_TIMEOUT_SECONDS) as response:
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        error.close()
        raise RequestError(_HTTP_ERRORS.get(error.code, "Parley could not complete the request. Try again.")) from error
    except URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise TimeoutError from error
        raise
    except HTTPException as error:
        raise OSError("The Parley connection ended before a complete response.") from error

    if len(raw) > _MAX_RESPONSE_BYTES:
        raise RequestError("Parley returned a response that was too large.")
    try:
        message = json.loads(raw)["choices"][0]["message"]
        return json.loads(message["content"])
    except (KeyError, IndexError, TypeError, ValueError, RecursionError) as error:
        raise RequestError("Parley returned an invalid JSON completion. Try again.") from error


class ParleyParser:
    def __init__(self, settings: ParleySettings, transport: ParleyTransport | None = None) -> None:
        self.settings = settings
        self.transport = transport or chat_completion
        system = (_PROMPTS / "system.md").read_text(encoding="utf-8").strip()
        self.prompts = {
            task: system + "\n\n" + (_PROMPTS / f"{task}.md").read_text(encoding="utf-8").strip()
            for task in ("wishlist", "delay", "repair")
        }

    def _extract(self, task: str, text: str, **context: object) -> object:
        try:
            return self.transport(self.settings, self.prompts[task], json.dumps({"text": text, **context}, ensure_ascii=False))
        except RequestError:
            raise
        except TimeoutError as error:
            raise RequestError("Parley took too long to respond. Try again.") from error
        except (OSError, ValueError) as error:
            raise RequestError("The Parley parser could not complete the request. Try again.") from error

    def wishlist_entries(self, text: str) -> tuple[str, ...]:
        return outputs.wishlist_entries(self._extract("wishlist", text), text)

    def delay_event(self, text: str) -> DelayEvent:
        return outputs.delay_event(self._extract("delay", text), text)

    def repair_event(self, text: str, **context: object) -> DelayEvent | ClosureEvent | outputs.ChangeReview:
        return outputs.repair_event(self._extract("repair", text, **context), text)
