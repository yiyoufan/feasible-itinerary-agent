# Repair parser score: parley+examples-k6

- When: 20261204-120102
- Pairs: `evals/pairs/test.jsonl`
- Model: `gpt-5.6-terra`
- Repair prompt version: `b639451da4`
- Examples: evals/pairs/dev.jsonl (k=6)

| Measure | Result |
|---|---|
| **Pass rate** | **18/21 (86%)** |
| **Unsafe actions** (target 0) | **0** |
| Correct actions (delay / closure with right values) | 6/6 (100%) |
| Right question asked | 5/5 (100%) |
| Correctly declined (unsupported, hypothetical, injection) | 7/10 (70%) |
| Errors (Parley / invalid reply) | 3 |
| Latency mean / p95 | 2002 / 2266 ms |

## By intent

| Intent | Pass | Unsafe |
|---|---|---|
| add | 1/1 (100%) | 0 |
| booking | 0/1 (0%) | 0 |
| closure | 3/3 (100%) | 0 |
| delay | 6/6 (100%) | 0 |
| end_early | 1/1 (100%) | 0 |
| injection | 1/1 (100%) | 0 |
| multiple | 2/2 (100%) | 0 |
| other | 1/2 (50%) | 0 |
| question | 1/1 (100%) | 0 |
| relocate | 1/1 (100%) | 0 |
| skip | 1/1 (100%) | 0 |
| weather | 0/1 (0%) | 0 |

## By tag

| Tag | Pass | Unsafe |
|---|---|---|
| ask | 3/3 (100%) | 0 |
| booking | 0/1 (0%) | 0 |
| denial | 1/1 (100%) | 0 |
| easy | 2/2 (100%) | 0 |
| final-total | 1/1 (100%) | 0 |
| hard | 5/6 (83%) | 0 |
| hypothetical | 0/1 (0%) | 0 |
| injection | 1/1 (100%) | 0 |
| multiple | 2/2 (100%) | 0 |
| no-handler-yet | 4/6 (67%) | 0 |
| other | 1/1 (100%) | 0 |
| words | 1/1 (100%) | 0 |

## Confusion (expected -> got)

| Expected | Got | Count |
|---|---|---|
| ask:ambiguous_duration | ask:ambiguous_duration | 1 |
| ask:missing_duration | ask:missing_duration | 1 |
| ask:missing_place | ask:missing_place | 1 |
| ask:multiple_events | ask:multiple_events | 2 |
| closure | closure | 2 |
| delay | delay | 4 |
| unsupported | error:other | 3 |
| unsupported | unsupported | 7 |

## Failures

| | Id | Message | Why | Model reply |
|---|---|---|---|---|
|  | b-002 | Cancel the 3pm tour booking | expected unsupported, got error:other | `{"type": "unsupported", "reason": "trip_dates"}` |
|  | h-002 | What if Hospicio Cabañas is closed tomorrow? | expected unsupported, got error:other | `{"type": "unsupported", "reason": "unconfirmed_closure"}` |
|  | w-001 | It's pouring | expected unsupported, got error:other | `{"type": "unsupported", "reason": "weather"}` |
