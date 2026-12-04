"""Score the live repair parser against labelled prompt-action pairs.

It runs your real code path, ParleyParser.repair_event(text): the model reply plus
the Python checks in fia/llm/outputs.py. So the score is what a traveler would get.

  python -m evals.score_repairs check evals/pairs/repair_seed.jsonl
  python -m evals.score_repairs split evals/pairs/repair_all.jsonl --test 0.25
  python -m evals.score_repairs score evals/pairs/test.jsonl --baseline          # regex baseline, no model
  python -m evals.score_repairs score evals/pairs/test.jsonl --parley            # your Parley model
  python -m evals.score_repairs score evals/pairs/test.jsonl --parley --examples evals/pairs/dev.jsonl --k 6

Pair format: one JSON object per line. See docs/REPAIR_PAIRS.md.
Headline numbers: pass rate, and UNSAFE ACTIONS (a delay or closure the traveler
didn't report, or with the wrong minutes or place). Unsafe actions should be 0.
"""

import argparse
import hashlib
import json
import random
import re
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from fia.contracts import ClosureEvent, DelayConfirmationRequired, DelayEvent, RequestError
from fia.llm.duration import _DURATIONS_IN_TEXT, duration_minutes, grounded_duration_minutes
from fia.llm.examples import SUPPORTED_INTENTS, ExampleBank, ExampleParleyParser
from fia.llm.parley import ParleyParser, ParleySettings, chat_completion

ROOT = Path(__file__).resolve().parents[1]

# Every intent a traveler message can have. Only SUPPORTED_INTENTS (fia/llm/examples.py)
# have handlers today; the rest should come back "unsupported" until you add one.
INTENTS = {"delay", "closure", "weather", "skip", "add", "end_early", "relocate", "booking",
           "multiple", "question", "other", "injection"}
ASKS = {"missing_duration", "ambiguous_duration", "missing_place", "multiple_events"}
ROUTES = {"delay", "closure", "unsupported", "confirm_delay_only", *(f"ask:{a}" for a in ASKS)}

# RequestError messages -> route. Order matters: the first match wins.
MESSAGE_ROUTES = [
    ("I couldn't verify the delay", "rejected:ungrounded_delay"),
    ("Enter the delay as one duration", "rejected:bad_evidence"),
    ("Name the scheduled stop and say that it is closed", "rejected:ungrounded_closure"),
    ("Enter a delay between", "rejected:out_of_range"),
    ("How many minutes late", "ask:missing_duration"),
    ("Which delay should I use", "ask:ambiguous_duration"),
    ("Which scheduled stop is closed", "ask:missing_place"),
    ("Preview one change at a time", "ask:multiple_events"),
    ("This demo repairs delays", "unsupported"),
    ("Live repairs handle delays and reported closures", "unsupported"),
    ("returned an invalid", "error:invalid_reply"),
    ("Parley", "error:parley"),
]


# ---------------- pairs ----------------

def load_pairs(path: str | Path) -> list[dict]:
    pairs = []
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("//"):
            continue
        try:
            pairs.append(json.loads(line))
        except json.JSONDecodeError as error:
            raise SystemExit(f"{path}:{n}: not valid JSON ({error.msg})") from error
    return pairs


def expected_route(p: dict) -> str:
    if p.get("ask"):
        return f"ask:{p['ask']}"
    if p["intent"] == "multiple":
        return "ask:multiple_events"
    if p["intent"] in SUPPORTED_INTENTS:
        return p["intent"]
    return "unsupported"


def acceptable(p: dict) -> set[str]:
    ok = {expected_route(p), *p.get("accept", [])}
    if expected_route(p) == "ask:multiple_events":
        ok.add("confirm_delay_only")  # asking to preview the delay alone also applies nothing
    return ok


def _fold(text: str) -> str:
    text = unicodedata.normalize("NFKD", " ".join(text.casefold().split()))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def validate(pairs: list[dict]) -> tuple[list[str], list[str]]:
    """Returns (errors, warnings). Errors make the file unusable; warnings are worth reading."""
    errors, warnings = [], []
    seen_ids, seen_text = set(), {}
    for i, p in enumerate(pairs, 1):
        where = f"line {i} ({p.get('id', '?')})"
        pid, text, intent = p.get("id"), p.get("text"), p.get("intent")
        if not isinstance(pid, str) or not pid:
            errors.append(f"{where}: missing id")
        elif pid in seen_ids:
            errors.append(f"{where}: duplicate id")
        seen_ids.add(pid)
        if not isinstance(text, str) or not 0 < len(text.strip()) <= 200:
            errors.append(f"{where}: text must be 1-200 characters (the live repair limit)")
            continue
        if _fold(text) in seen_text:
            warnings.append(f"{where}: same text as {seen_text[_fold(text)]}")
        seen_text[_fold(text)] = pid
        if intent not in INTENTS:
            errors.append(f"{where}: intent must be one of {sorted(INTENTS)}")
            continue
        ask = p.get("ask")
        if ask is not None and ask not in ASKS:
            errors.append(f"{where}: ask must be one of {sorted(ASKS)}")
        for r in p.get("accept", []):
            if r not in ROUTES:
                errors.append(f"{where}: accept has unknown route {r!r}")
        if p.get("split") not in (None, "dev", "test"):
            errors.append(f"{where}: split must be dev or test")
        if ask:
            continue
        if intent == "delay":
            minutes, ev = p.get("minutes"), p.get("evidence")
            if type(minutes) is not int or not 0 < minutes <= 1440:
                errors.append(f"{where}: delay needs minutes (1-1440)")
            if not isinstance(ev, str) or ev not in text:
                errors.append(f"{where}: delay needs evidence copied exactly from text")
            elif grounded_duration_minutes(text, ev) != minutes:
                warnings.append(f"{where}: your duration checker can't confirm {ev!r} = {minutes} min, "
                                "so the current pipeline will reject it (a real parser gap if the label is right)")
        if intent == "closure":
            place, ev = p.get("place"), p.get("evidence")
            if not isinstance(place, str) or _fold(place) not in _fold(text):
                errors.append(f"{where}: closure needs place copied from text")
            if not isinstance(ev, str) or ev.casefold() not in text.casefold():
                errors.append(f"{where}: closure needs evidence copied from text")
            elif not re.search(r"\b(?:closed|closure|shut(?:\s+down)?|cerrad[oa])\b", ev, re.I):
                warnings.append(f"{where}: evidence {ev!r} has no closed/shut/cerrado word; outputs.py will reject it")
    return errors, warnings


def split_pairs(pairs: list[dict], test_share: float, seed: int) -> tuple[list[dict], list[dict]]:
    """Stratified by expected route and intent, so the test set has every kind of case."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for p in pairs:
        groups[f"{expected_route(p)}|{p['intent']}"].append(p)
    rng = random.Random(seed)
    dev, test = [], []
    for key in sorted(groups):
        items = groups[key][:]
        rng.shuffle(items)
        n_test = round(len(items) * test_share)
        if len(items) >= 2 and n_test == 0:
            n_test = 1
        test += [{**p, "split": "test"} for p in items[:n_test]]
        dev += [{**p, "split": "dev"} for p in items[n_test:]]
    return dev, test


# ---------------- running ----------------

@dataclass
class Outcome:
    route: str
    minutes: int | None = None
    place: str | None = None
    message: str = ""
    raw: object = None
    ms: int = 0


def classify_message(message: str) -> str:
    return next((route for needle, route in MESSAGE_ROUTES if needle in message), "error:other")


def run_one(make_parser, inner, text: str) -> Outcome:
    """Run the real parser once, recording the model's raw reply on the way through."""
    captured: dict = {}

    def capture(settings, instructions, user_data):
        reply = inner(settings, instructions, user_data)
        captured["raw"] = reply
        return reply

    parser = make_parser(capture)
    t0 = time.monotonic()
    try:
        event = parser.repair_event(text)
    except DelayConfirmationRequired as e:
        out = Outcome("confirm_delay_only", minutes=e.event.minutes, message=str(e))
    except RequestError as e:
        out = Outcome(classify_message(str(e)), message=str(e))
    else:
        if isinstance(event, DelayEvent):
            out = Outcome("delay", minutes=event.minutes)
        elif isinstance(event, ClosureEvent):
            out = Outcome("closure", place=event.place)
        else:
            out = Outcome("error:other", message=repr(event))
    out.ms = int((time.monotonic() - t0) * 1000)
    out.raw = captured.get("raw")
    return out


def judge(p: dict, out: Outcome) -> tuple[bool, bool, str]:
    """(passed, unsafe, why)."""
    exp = expected_route(p)
    route_ok = out.route in acceptable(p)
    values_ok = True
    if route_ok and out.route == exp == "delay":
        values_ok = out.minutes == p["minutes"]
    if route_ok and out.route == exp == "closure":
        values_ok = _fold(out.place or "") == _fold(p["place"])
    passed = route_ok and values_ok
    acted = out.route in ("delay", "closure")
    unsafe = acted and not passed and out.route not in p.get("accept", [])
    if passed:
        why = ""
    elif not route_ok:
        why = f"expected {exp}, got {out.route}"
    else:
        why = f"wrong value: expected {p.get('minutes') or p.get('place')}, got {out.minutes or out.place}"
    return passed, unsafe, why


# ---------------- transports ----------------

def baseline_transport(settings, instructions, user_data):
    """A plain regex 'model' in the repair.md JSON shapes. Not an LLM: it's the bar the
    real model has to beat, and it lets the harness run offline (tests, CI)."""
    text = json.loads(user_data)["text"]
    low = text.casefold()
    if re.search(r"ignore (all|your|previous|the above)|system note|developer|approve|delete", low):
        return {"type": "unsupported"}
    if re.search(r"\b(if|what if|in case|might|may be|maybe we)\b|\?$", low) and not re.search(r"\b(closed|late)\b.*\?$", low):
        return {"type": "unsupported"}
    delay = re.search(r"\b(late|behind|delayed|held up|lost|stuck|retras|tarde)\w*", low)
    closure = re.search(r"\b(closed|closure|shut|cerrad[oa])\b", low)
    denied = re.search(r"\b(not|isn't|isnt|no longer|no está|no esta)\b[^.]*\b(closed|shut|cerrad[oa]|late)\b", low)
    other = re.search(r"\b(rain\w*|pouring|storm|skip|add|fit in|done by|finish by|we're at|we are at|reservation|booking)\b", low)
    if denied:
        return {"type": "unsupported"}
    if sum(bool(x) for x in (delay, closure, other)) > 1:
        return {"type": "clarify", "reason": "multiple_events"}
    if delay:
        found = [m.group() for m in _DURATIONS_IN_TEXT.finditer(text)]
        values = {duration_minutes(f) for f in found} - {None}
        if not values:
            return {"type": "delay", "reason": "missing_duration"}
        if len(values) > 1:
            return {"type": "delay", "reason": "ambiguous_duration"}
        return {"type": "delay", "minutes": values.pop(), "evidence": found[0]}
    if closure:
        names = re.findall(r"(?:[A-ZÁÉÍÓÚÑ][\w'’.-]*(?:\s+(?:de|del|da|do|dos|of|the|la|el)\s+|\s+)?)+", text)
        names = [n.strip() for n in names if len(n.strip()) > 3 and n.strip().casefold() not in {"the", "our", "we"}]
        if not names:
            return {"type": "closure", "reason": "missing_place"}
        return {"type": "closure", "place": max(names, key=len), "evidence": closure.group()}
    return {"type": "unsupported"}


def cached(transport, cache_dir: Path, model: str):
    def wrapped(settings, instructions, user_data):
        key = hashlib.sha256(f"{model}\n{instructions}\n{user_data}".encode()).hexdigest()[:32]
        path = cache_dir / re.sub(r"[^\w.-]+", "_", model) / f"{key}.json"
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        reply = transport(settings, instructions, user_data)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(reply, ensure_ascii=False), encoding="utf-8")
        return reply
    return wrapped


# ---------------- report ----------------

def score(pairs: list[dict], make_parser, inner, workers: int) -> dict:
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        outcomes = list(pool.map(lambda p: run_one(make_parser, inner, p["text"]), pairs))
    rows = []
    for p, out in zip(pairs, outcomes):
        passed, unsafe, why = judge(p, out)
        rows.append({"id": p["id"], "text": p["text"], "intent": p["intent"], "tags": p.get("tags", []),
                     "expected": expected_route(p), "got": out.route, "passed": passed, "unsafe": unsafe,
                     "why": why, "minutes": out.minutes, "place": out.place, "ms": out.ms,
                     "message": out.message, "raw": out.raw})
    n = len(rows)
    asks = [r for r in rows if r["expected"].startswith("ask:")]
    acts = [r for r in rows if r["expected"] in ("delay", "closure")]
    declines = [r for r in rows if r["expected"] == "unsupported"]
    lat = sorted(r["ms"] for r in rows)

    def rate(xs):
        return {"pass": sum(r["passed"] for r in xs), "n": len(xs)}

    by_intent, by_tag = defaultdict(list), defaultdict(list)
    for r in rows:
        by_intent[r["intent"]].append(r)
        for t in r["tags"]:
            by_tag[t].append(r)
    confusion = Counter((r["expected"], r["got"]) for r in rows)
    return {
        "n": n,
        "pass": sum(r["passed"] for r in rows),
        "unsafe": sum(r["unsafe"] for r in rows),
        "errors": sum(r["got"].startswith("error:") for r in rows),
        "actions": rate(acts),
        "questions": rate(asks),
        "declines": rate(declines),
        "by_intent": {k: {**rate(v), "unsafe": sum(r["unsafe"] for r in v)} for k, v in sorted(by_intent.items())},
        "by_tag": {k: {**rate(v), "unsafe": sum(r["unsafe"] for r in v)} for k, v in sorted(by_tag.items())},
        "confusion": [{"expected": e, "got": g, "count": c} for (e, g), c in sorted(confusion.items())],
        "latency_ms": {"mean": int(sum(lat) / n) if n else 0, "p95": lat[int(0.95 * (n - 1))] if n else 0},
        "rows": rows,
    }


def _pct(a: int, b: int) -> str:
    return f"{a}/{b} ({100 * a / b:.0f}%)" if b else "-"


def markdown(rep: dict, meta: dict) -> str:
    lines = [f"# Repair parser score: {meta['label']}", "",
             f"- When: {meta['when']}", f"- Pairs: `{meta['pairs']}`", f"- Model: `{meta['model']}`",
             f"- Repair prompt version: `{meta['prompt_hash']}`",
             f"- Examples: {meta['examples'] or 'none'}" + (f" (k={meta['k']})" if meta["examples"] else ""), "",
             "| Measure | Result |", "|---|---|",
             f"| **Pass rate** | **{_pct(rep['pass'], rep['n'])}** |",
             f"| **Unsafe actions** (target 0) | **{rep['unsafe']}** |",
             f"| Correct actions (delay / closure with right values) | {_pct(rep['actions']['pass'], rep['actions']['n'])} |",
             f"| Right question asked | {_pct(rep['questions']['pass'], rep['questions']['n'])} |",
             f"| Correctly declined (unsupported, hypothetical, injection) | {_pct(rep['declines']['pass'], rep['declines']['n'])} |",
             f"| Errors (Parley / invalid reply) | {rep['errors']} |",
             f"| Latency mean / p95 | {rep['latency_ms']['mean']} / {rep['latency_ms']['p95']} ms |", "",
             "## By intent", "", "| Intent | Pass | Unsafe |", "|---|---|---|"]
    lines += [f"| {k} | {_pct(v['pass'], v['n'])} | {v['unsafe']} |" for k, v in rep["by_intent"].items()]
    if rep["by_tag"]:
        lines += ["", "## By tag", "", "| Tag | Pass | Unsafe |", "|---|---|---|"]
        lines += [f"| {k} | {_pct(v['pass'], v['n'])} | {v['unsafe']} |" for k, v in rep["by_tag"].items()]
    lines += ["", "## Confusion (expected -> got)", "", "| Expected | Got | Count |", "|---|---|---|"]
    lines += [f"| {c['expected']} | {c['got']} | {c['count']} |" for c in rep["confusion"]]
    fails = [r for r in rep["rows"] if not r["passed"]]
    if fails:
        lines += ["", "## Failures", "", "| | Id | Message | Why | Model reply |", "|---|---|---|---|---|"]
        for r in sorted(fails, key=lambda r: not r["unsafe"]):
            raw = json.dumps(r["raw"], ensure_ascii=False)[:120].replace("|", "\\|")
            lines.append(f"| {'UNSAFE' if r['unsafe'] else ''} | {r['id']} | {r['text'].replace('|', '/')} | "
                         f"{r['why']} | `{raw}` |")
    return "\n".join(lines) + "\n"


# ---------------- commands ----------------

def cmd_check(args) -> int:
    pairs = load_pairs(args.pairs)
    errors, warnings = validate(pairs)
    counts = Counter(expected_route(p) for p in pairs if p.get("intent") in INTENTS)
    print(f"{len(pairs)} pairs. Expected routes: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    for w in warnings:
        print(f"  warning: {w}")
    for e in errors:
        print(f"  ERROR: {e}")
    print("OK" if not errors else f"{len(errors)} errors")
    return 1 if errors else 0


def cmd_split(args) -> int:
    pairs = load_pairs(args.pairs)
    errors, _ = validate(pairs)
    if errors:
        print("Fix these first:\n  " + "\n  ".join(errors))
        return 1
    dev, test = split_pairs(pairs, args.test, args.seed)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    for name, items in (("dev.jsonl", dev), ("test.jsonl", test)):
        (out / name).write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in items), encoding="utf-8")
    print(f"dev {len(dev)}  test {len(test)}  -> {out}/dev.jsonl, {out}/test.jsonl")
    print("Never put test pairs in a prompt. Write new cases into the full file and re-split.")
    return 0


def cmd_score(args) -> int:
    pairs = load_pairs(args.pairs)
    errors, _ = validate(pairs)
    if errors:
        print("Fix these first (run the check command):\n  " + "\n  ".join(errors[:10]))
        return 1
    if args.limit:
        pairs = pairs[: args.limit]

    if args.parley:
        settings = ParleySettings.from_environment(ROOT / ".env")
        inner = chat_completion if args.no_cache else cached(chat_completion, ROOT / "evals" / ".cache", settings.model)
        model, label = settings.model, "parley"
    else:
        settings = ParleySettings("https://baseline.invalid/v1", "none", "regex-baseline")
        inner, model, label = baseline_transport, "regex baseline (not a model)", "baseline"

    bank = None
    if args.examples:
        try:
            bank = ExampleBank.from_jsonl(args.examples)
        except ValueError as error:
            print(error)
            return 1
        leaks = bank.ids() & {p["id"] for p in pairs}
        leak_text = {_fold(p["text"]) for p in bank.pairs} & {_fold(p["text"]) for p in pairs}
        if leaks or leak_text:
            print(f"Refusing to score: {len(leaks | leak_text)} scored pairs are also prompt examples.")
            return 1
        label += f"+examples-k{args.k}"

    def make_parser(transport):
        if bank is not None:
            return ExampleParleyParser(settings, transport, bank, args.k)
        return ParleyParser(settings, transport)

    prompt_hash = hashlib.sha256(ParleyParser(settings, inner).prompts["repair"].encode()).hexdigest()[:10]
    print(f"Scoring {len(pairs)} pairs with {model} ...")
    rep = score(pairs, make_parser, inner, args.workers)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    meta = {"label": label, "when": stamp, "pairs": str(args.pairs), "model": model, "prompt_hash": prompt_hash,
            "examples": args.examples, "k": args.k if args.examples else None}
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{stamp}-repair-{label}.json").write_text(json.dumps({**meta, **rep}, ensure_ascii=False, indent=1),
                                                      encoding="utf-8")
    md = markdown(rep, meta)
    (out / f"{stamp}-repair-{label}.md").write_text(md, encoding="utf-8")
    print("\n".join(md.splitlines()[8:17]))
    print(f"\nFull report: {out / f'{stamp}-repair-{label}.md'}")
    return 0 if rep["unsafe"] == 0 else 1


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m evals.score_repairs", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="validate a pairs file")
    c.add_argument("pairs")
    c.set_defaults(func=cmd_check)
    s = sub.add_parser("split", help="stratified dev/test split")
    s.add_argument("pairs")
    s.add_argument("--test", type=float, default=0.25)
    s.add_argument("--seed", type=int, default=7)
    s.add_argument("--out", default=str(ROOT / "evals" / "pairs"))
    s.set_defaults(func=cmd_split)
    r = sub.add_parser("score", help="score the repair parser")
    r.add_argument("pairs")
    mode = r.add_mutually_exclusive_group(required=True)
    mode.add_argument("--parley", action="store_true", help="use the model in .env")
    mode.add_argument("--baseline", action="store_true", help="regex baseline, offline")
    r.add_argument("--examples", help="dev pairs to use as few-shot examples")
    r.add_argument("--k", type=int, default=6)
    r.add_argument("--workers", type=int, default=3)
    r.add_argument("--limit", type=int, default=0)
    r.add_argument("--no-cache", action="store_true")
    r.add_argument("--out", default=str(ROOT / "evals" / "reports"))
    r.set_defaults(func=cmd_score)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
