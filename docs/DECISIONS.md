# Decisions

Dated entries for rule and scope changes. Newest first. Add an entry in the same PR as the change.

## 2026-12-04: Workflow adopted

- Build order: external dependencies (Google billing, routing) checked first, then contracts, verifier, solver, repair, live data, agent, UI, evals.
- The verifier and the solver have different owners.
- Hourly rain is enforced in the solver with interval removal, not only by day.
- Scope cut stands: no flights, hotels, price comparison, budget calculator, recommendations, or multi-city trips.
