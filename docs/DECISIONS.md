# Decisions

Dated entries for rule and scope changes. Newest first. Add an entry in the same PR as the change.

## 2026-12-04: Live research milestone

- The `--live` website builds trips from live public sources and uses the configured Parley model to extract travel constraints. It uses OR-Tools when installed and checks the result with the itinerary verifier.
- Hotel suggestions and date-specific offer-search links appear beside explicit budget caps. A cap does not establish a supplier quote. Historical weather stays distinct from forecasts.
- The existing Lisbon fixture remains available for regression tests and the offline demo.

## 2026-12-04: Parley Chat Completions client

- The local server can opt into Parley's documented Chat Completions format with `--parser parley`. That mode reads `.env` or process environment settings and uses the configured API model ID.

## 2026-12-04: Parley prompt and tool contracts

- The Plan and Repair forms select separate versioned prompts. Model replies must quote the source text for wishlist entries and delays. Python checks the quotes before calling the itinerary tools.
- A mixed delay and other repair request can produce a session-scoped delay-only confirmation. Confirming it creates a verified draft that requires its own approval.
- The website accepts an injected Parley parser for connected runs. The standard launch uses the fixture parser.

## 2026-12-04: First local demo

- The first website uses a two-day Lisbon fixture and a deterministic scheduler. Plan and delay repair both pass through the independent verifier.
- The server stores a verified draft before applying an initial itinerary or a repair. Approval identifies the pending draft in the current session.
- The demo uses a fixed Lisbon clock and supports the first repair level, a delay that preserves today's stop order. The CLI smoke run uses the same pipeline as the web app.
- The default parser runs offline. GPT-6 Luna can be wired in through the Parley adapter when the transport and model ID are available.

## 2026-12-04: Workflow adopted

- Build order: external dependencies (Google billing, routing) checked first, then contracts, verifier, solver, repair, live data, agent, UI, evals.
- The verifier and the solver have different owners.
- Hourly rain is enforced in the solver with interval removal, not only by day.
- Scope cut stands: no flights, hotels, price comparison, budget calculator, recommendations, or multi-city trips.
