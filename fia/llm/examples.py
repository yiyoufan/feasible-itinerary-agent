"""Few-shot examples for the live repair prompt, picked per message from the dev pairs.

How it works: for each traveler message, pick the k labelled dev pairs that look most
similar (plus at least one "ask" and one "unsupported" example when available) and
append them to the repair prompt as message -> exact JSON reply. The model sees a
handful of relevant cases instead of all 200, which keeps requests small and fast.

Rules:
- Only pairs marked "split": "dev" (or with no split) are ever used. Pairs marked
  "split": "test" are refused, so the test score stays honest.
- Examples go in the system instructions (team-written, trusted). The traveler's
  message stays in the user field as data, exactly as before.
- Python still validates every reply (outputs.repair_event); examples change nothing there.

Turn it on by setting FIA_REPAIR_EXAMPLES=evals/pairs/dev.jsonl (and optionally
FIA_REPAIR_EXAMPLES_K=6) and building the parser with `repair_parser(settings)`.
"""

import json
import os
import re
import unicodedata
from pathlib import Path

from fia.contracts import RequestError
from fia.llm.parley import ParleyParser, ParleySettings, ParleyTransport, chat_completion

SUPPORTED_INTENTS = frozenset({"delay", "closure"})  # keep in sync with evals/score_repairs.py
_WORD = re.compile(r"[a-z0-9]+")


def _norm(text: str) -> str:
    text = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def _features(text: str) -> tuple[set[str], set[str]]:
    words = set(_WORD.findall(_norm(text)))
    flat = " ".join(sorted(words))
    grams = {flat[i:i + 3] for i in range(max(0, len(flat) - 2))}
    return words, grams


def _similarity(a: tuple[set[str], set[str]], b: tuple[set[str], set[str]]) -> float:
    def jac(x: set[str], y: set[str]) -> float:
        return len(x & y) / len(x | y) if x or y else 0.0
    return 0.6 * jac(a[0], b[0]) + 0.4 * jac(a[1], b[1])


def reply_for(pair: dict) -> dict:
    """The exact JSON the repair prompt should return for a labelled pair."""
    ask, intent = pair.get("ask"), pair["intent"]
    if ask in ("missing_duration", "ambiguous_duration"):
        return {"type": "delay", "reason": ask}
    if ask == "missing_place":
        return {"type": "closure", "reason": "missing_place"}
    if ask == "multiple_events" or intent == "multiple":
        return {"type": "clarify", "reason": "multiple_events"}
    if intent == "delay" and "delay" in SUPPORTED_INTENTS:
        return {"type": "delay", "minutes": pair["minutes"], "evidence": pair["evidence"]}
    if intent == "closure" and "closure" in SUPPORTED_INTENTS:
        return {"type": "closure", "place": pair["place"], "evidence": pair["evidence"]}
    return {"type": "unsupported"}


def _route(pair: dict) -> str:
    reply = reply_for(pair)
    return reply["type"] if "reason" not in reply else "ask"


class ExampleBank:
    def __init__(self, pairs: list[dict]) -> None:
        if any(p.get("split") == "test" for p in pairs):
            raise ValueError("Refusing to use test pairs as prompt examples. Pass the dev file.")
        usable = []
        for p in pairs:
            needs_evidence = p["intent"] in SUPPORTED_INTENTS and not p.get("ask")
            if needs_evidence and not p.get("evidence"):
                continue  # can't show a correct reply without the quoted phrase
            usable.append(p)
        self.pairs = usable
        self._features = [_features(p["text"]) for p in usable]

    @classmethod
    def from_jsonl(cls, path: str | Path) -> "ExampleBank":
        lines = Path(path).read_text(encoding="utf-8").splitlines()
        return cls([json.loads(line) for line in lines if line.strip()])

    def ids(self) -> set[str]:
        return {p["id"] for p in self.pairs}

    def select(self, text: str, k: int = 6) -> list[dict]:
        if not self.pairs or k <= 0:
            return []
        query = _features(text)
        ranked = sorted(range(len(self.pairs)), key=lambda i: _similarity(query, self._features[i]), reverse=True)
        chosen = ranked[:k]
        for route in ("ask", "unsupported"):  # always show the model how to decline or ask
            if not any(_route(self.pairs[i]) == route for i in chosen):
                extra = next((i for i in ranked if _route(self.pairs[i]) == route and i not in chosen), None)
                if extra is not None:
                    chosen = chosen[:-1] + [extra] if len(chosen) >= k else chosen + [extra]
        return [self.pairs[i] for i in chosen]

    @staticmethod
    def render(examples: list[dict]) -> str:
        if not examples:
            return ""
        lines = ["## Worked examples", "",
                 "Each example shows a traveler message and the exact JSON to return. "
                 "Follow the same rules for the real message."]
        for p in examples:
            lines += ["", f"text: {json.dumps(p['text'], ensure_ascii=False)}",
                      f"reply: {json.dumps(reply_for(p), ensure_ascii=False)}"]
        return "\n".join(lines)


class ExampleParleyParser(ParleyParser):
    """ParleyParser that adds per-message examples to the repair prompt only."""

    def __init__(self, settings: ParleySettings, transport: ParleyTransport = chat_completion,
                 bank: ExampleBank | None = None, k: int = 6) -> None:
        super().__init__(settings, transport)
        self.bank = bank
        self.k = k

    def _extract(self, task: str, text: str) -> object:
        if task != "repair" or self.bank is None:
            return super()._extract(task, text)
        instructions = self.prompts["repair"] + "\n\n" + self.bank.render(self.bank.select(text, self.k))
        try:
            return self.transport(self.settings, instructions, json.dumps({"text": text}, ensure_ascii=False))
        except RequestError:
            raise
        except TimeoutError as error:
            raise RequestError("Parley took too long to respond. Try again.") from error
        except (OSError, ValueError) as error:
            raise RequestError("The Parley parser could not complete the request. Try again.") from error


_ROOT = Path(__file__).resolve().parents[2]
_BANKS: dict[tuple[str, float], ExampleBank] = {}


def _env_file_value(name: str) -> str:
    """Read one setting from the repo's .env (the Parley loader only reads PARLEY_* keys)."""
    try:
        lines = (_ROOT / ".env").read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return ""
    for line in lines:
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == name:
            return value.strip().strip('"').strip("'")
    return ""


def _setting(name: str, default: str = "") -> str:
    return os.environ.get(name, "").strip() or _env_file_value(name) or default


def _bank(path: str) -> ExampleBank:
    full = Path(path) if Path(path).is_absolute() else _ROOT / path
    key = (str(full), full.stat().st_mtime)
    if key not in _BANKS:
        _BANKS.clear()
        _BANKS[key] = ExampleBank.from_jsonl(full)
    return _BANKS[key]


def repair_parser(settings: ParleySettings) -> ParleyParser:
    """The parser to use for live repairs: with examples if FIA_REPAIR_EXAMPLES is set
    (environment variable or .env), e.g. FIA_REPAIR_EXAMPLES=evals/pairs/dev.jsonl."""
    path = _setting("FIA_REPAIR_EXAMPLES")
    if not path:
        return ParleyParser(settings)
    k = int(_setting("FIA_REPAIR_EXAMPLES_K", "6"))
    return ExampleParleyParser(settings, bank=_bank(path), k=k)
