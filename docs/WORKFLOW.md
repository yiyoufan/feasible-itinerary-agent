# Feasible ItineraryAgent: team workflow

Working plan for the Plan + Repair agent. Source: *Feasible ItineraryAgent — Plan + Repair* (HODLHack, Dec 2 2026), kept in the "DL hackathon" project. This file turns that plan into who does what, in what order, and how we keep it honest.

## 1. Principles that set the order

The product's claim is "every plan has passed an independent check." That gives five rules:

1. **Define "correct" before building.** Verifier rules and data contracts come first.
2. **Find external blockers early.** Google billing and the routing server can stop the whole project, so they are checked in hour 0.
3. **Build the solver and the verifier separately, by different people.** When they disagree, one of them is wrong, and we want to find out before the demo.
4. **Repair reuses plan code.** It is built after plan mode works, not in parallel.
5. **UI last.** It only displays what the core has already checked.

## 2. Roles

Suggested split for 4–5 people. With 2–3 people, merge rows, but keep the rule that the verifier owner is never the solver owner.

| Role | Owns | Code |
|---|---|---|
| Lead / contracts | JSON schemas (Place, Stop, Plan, TripState, Event, Violation, Diff), integration, decision log | `contracts/`, `docs/DECISIONS.md` |
| Data | resolve_places, check_place_status, travel_matrix (OSRM with flagged fallback), weather, caching, recorded fixtures | `backend/data/`, `fixtures/` |
| Solver & repair | OR-Tools VRPTW model, dropped-stop reasons, ladder L0–L3 | `backend/solver/` |
| Verifier & evals | verify_itinerary (imports nothing from the solver), mutation tests, eval runner, red-team report | `backend/verifier/`, `evals/` |
| Agent & safety | tool loop, apply_event validation, system prompt, untrusted-data wrapping, propose_action gate, call and repair caps | `backend/agent/` |
| App | chat, map, timetable, diff view, approval button, .ics export | `frontend/` |

## 3. Build order

### Hour 0: blocking items, do these first

- [ ] **Google Places (New):** billing account and API key with a usage cap and alerts. Confirm field names, billing tiers and free caps on Google's own pricing page before relying on them.
- [ ] **Routing:** send one `/table/v1/foot/` request to the OSRM demo server. If it is car-only or rate-limited, decide now between self-hosting and the flagged straight-line fallback (distance × 1.3, walking speed).
- [ ] **Record fixtures:** 15 Lisbon places (include one invented name and one permanently closed venue), one OSRM table, one Open-Meteo hourly forecast. Commit them under `fixtures/`. Everything downstream runs on these, so nobody needs quota to work.

### Step 1: Contracts (1–2 h)

Write the schemas and the Event type. Then freeze them. Changes go through a PR labelled `contract`, with two approvals.

### Step 2: Verifier, before the solver

Implement the six checks from the plan. Each returns a `Violation` with a code and a stop ID.

- real place ID on every stop
- each visit inside opening hours, in destination local time
- every gap ≥ travel time + 10 min buffer
- no outdoor stop in rain (hourly where the forecast has it)
- all must-dos present
- frozen and pinned stops untouched

Tests:
- one hand-built plan that should pass
- one hand-built failing plan per check, asserting the exact violation code
- **mutation test:** take any plan the solver returns, change one time or swap one stop, and assert the verifier rejects it. Track the kill rate. It should be close to 100%.

### Step 3: Solver, on fixtures

Add these in order, and test each one before moving on:

1. One day, hotel as start and end, visit durations.
2. Opening hours, including a weekday closure (Mondays), on one time axis: day *d* offset by 24 h × *d*.
3. Several days, one vehicle per day.
4. Must-dos as hard constraints. Optional stops get penalties.
5. Weather: day level via `SetAllowedVehiclesForIndex`, **and hour level via `RemoveInterval`**. The day-level rule alone does not stop an outdoor visit in rainy hours, and the requirements say it must. Forbid start times in rainy hours, then let the verifier check the whole visit.
6. Dropped-stop reasons: for each optional stop the solver dropped, insert it into the final plan and ask the verifier which check fails first. That violation is the reason shown to the user. This avoids pulling reasons out of OR-Tools directly.
7. Infeasible must-dos: re-solve with must-dos at a very high penalty, report the one that doesn't fit, and offer options.

Limits: 5 s per solve, 15 s per repair. On timeout, return the best plan from a lower level and flag it.

### Step 4: Repair ladder, on fixtures

- `apply_event` turns a message into a structured event and validates it. It rejects past times, unknown place IDs and edits to completed stops.
- L0: shift times, same order. L1: re-solve today, other days frozen. L2: re-solve remaining days. L3: return 2–3 trade-off options to the user.
- Acceptance: the four repair eval cases pass on fixtures before any live API is used.

### Step 5: Live data behind the same interfaces

Swap fixtures for real calls without changing function signatures.

- Cache keys: Places by place ID and field mask; OSRM by a hash of the coordinate list; weather by latitude, longitude and hour.
- Run the full eval set once against live data. Each difference from the fixtures is logged as a finding.

### Step 6: Agent loop

- The system prompt lives in `backend/agent/system_prompt.md` and is versioned like code.
- Caps: 12 tool calls, 2 repairs and 60 s per user message.
- Tool output and pasted text go inside `<untrusted_data>`. Only server-side code can trigger `apply_event` or `propose_action`.
- The current time comes from the server clock or the demo control, never from user text.

### Step 7: App

Chat, Leaflet with OpenStreetMap tiles (with attribution), timetable, diff view, approval button for `propose_action`, and .ics export with locations and map links. Freeze the UI at the agreed time. Anything unfinished is cut, not rushed.

### Step 8: Evals and red team

- Ten eval cases: six from plan §3.9 and four from §3.11.
- Each run reports the pass rate and failures by type (invented place, hours violation, impossible transfer, weather violation, must-do lost, injection followed, timeout). For repair it also reports average level used, stops changed and latency.
- **Hard invariants must be 100%:** no invented place, no frozen stop moved, no outdoor stop in rain, no must-do dropped silently, no injected action executed. Soft metrics are reported but not gated.

## 4. Gaps in the plan to close

Found while writing this workflow:

1. The solver mechanism in §3.3 covers rain by day only. Hourly rain is handled in Step 3.5 above.
2. The time-zone and overnight-hours eval case (§3.8) is not one of the ten eval cases. Add it.
3. Three red-team attacks have no eval case: fake disruption hidden in pasted content, time travel ("it's actually 8am") and silent booking change. Add one each.
4. "Feasible in a day" is optimistic for this scope. Treat the timeline in §3.10 as the real schedule. If behind, cut features, never gates.
5. The OSRM walking profile is unverified. Hour 0 covers it.
6. Several numbers (Places tiers, free caps, OSRM limits) come from third-party sites. Verify them on the provider pages.

## 5. Git workflow

- `main` is protected: PR required, CI must pass, one approval. Two approvals for `contracts/`. The verifier owner reviews `backend/verifier/`. Enforce this with `CODEOWNERS`.
- Branch names: `feat/solver-vrptw`, `fix/tz-local-axis`. Keep PRs small and tied to one issue.
- Commit messages follow Conventional Commits, e.g. `feat(verifier): add opening-hours check`.
- Each PR lists which eval cases it affects. If results change, it includes the new file in `evals/reports/`.
- Secrets: `.env` is git-ignored, and `.env.example` lists variable names only. Turn on GitHub secret scanning and push protection. Keys live only in server environment variables.
- Issues: one per step above. Labels: `area:data`, `area:solver`, `area:verifier`, `area:agent`, `area:app`, `invariant`.

## 6. CI (GitHub Actions)

Add the skeleton in Step 1. Jobs:

1. `ruff` lint
2. unit tests (`pytest`)
3. verifier tests, including the mutation kill rate
4. eval run on fixtures (no network access in CI)
5. `gitleaks` secret scan

The build goes red if any hard invariant fails.

## 7. Definition of done (per PR)

- Contract updated if a shape changed.
- Tests added, and the verifier still passes every fixture.
- The relevant eval case passes, or a finding is logged.
- No secrets committed. Any rule change is recorded in `docs/DECISIONS.md`.

## 8. Cadence

- 15-minute standup at a fixed time.
- Agree the feature-freeze time now, not later.
- Track one number every day: eval pass rate and open red-team failures.
- Each rule change (for example, "must-dos are never droppable") gets a dated entry in `docs/DECISIONS.md`.

## 9. Risks

| Risk | Mitigation |
|---|---|
| Google billing blocks everything | Hour 0, tested first. Recorded fixtures let work continue without it. |
| Routing server is car-only or rate-limited | One `/table` call per solve, caching, flagged straight-line fallback |
| Time zones | One destination-local time axis per trip; eval case for overnight hours |
| Solver won't converge | 5 s / 15 s limits; return the best lower-level plan and flag it |
| Prompt injection through pasted text | Untrusted-data wrapping; server-side gate on `propose_action` |
| Quota drain | Caching, per-IP limits, usage alerts |
| Scope creep | The cut list in plan §3.1 is binding: no flights, hotels, budget, recommendations or multi-city trips |
