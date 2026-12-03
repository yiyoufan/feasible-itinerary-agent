# feasible-itinerary-agent

Plan + Repair trip agent. It turns a traveler's saved places into a multi-day timetable that has passed an independent check, and re-plans the rest of the day when plans break.

Source plan: *Feasible ItineraryAgent — Plan + Repair* (HODLHack, MIT 15.773, Dec 2 2026).

## Docs

- [Team workflow](docs/WORKFLOW.md): roles, build order, git and CI rules, definition of done
- [Decisions](docs/DECISIONS.md): dated log of rule changes

## Run the local Lisbon demo

Run the server from the `feasible-itinerary-agent` folder with Python 3.10 or newer. If your PowerShell terminal opens in the parent folder, first run `Set-Location .\feasible-itinerary-agent`. The demo uses the standard library and runs offline.

```powershell
py -m fia.web
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000). The sample wishlist is prefilled so you can start with **Build itinerary**. The site also accepts names, catalog aliases, and full Google Maps place or search links with a place name, one per line. Enter explicit must-dos in the separate field.

1. Build the timetable. The wishlist results flag one unknown stop and one fixture marked permanently closed.
2. Approve the verified itinerary. The repair form uses a fixed Lisbon demo clock.
3. Preview the sample 30-minute delay. The page shows the two time changes alongside the current approved timetable.
4. Approve the repair to apply it. Try a 90-minute delay on a fresh sample plan to see the failure report when the shift conflicts with the pinned booking.

The schedule uses illustrative opening hours, travel times, and rain windows in `fixtures/lisbon/trip.json`. The scheduler tries the earliest available slots, and a separate verifier checks each draft. This demo supports delaying the remaining visits in today's existing order. Browser sessions are kept in memory until the server stops. Run `py -m fia.web --port 8001` if port 8000 is occupied.

## Smoke run and tests

```powershell
py -m fia.cli smoke
py -m unittest discover -s tests -v
```

## Parley integration point

The demo defaults to `FixtureParser`. When Parley is ready, use the setting names in [.env.example](.env.example) and load them into the server environment. Set `PARLEY_MODEL` to the exact GPT-6 Luna model ID Parley provides. `ParleySettings` reads the settings from the process environment. Keep local values in a git-ignored `.env` if you use an environment loader.

In [fia/llm/parley.py](fia/llm/parley.py), supply a transport that uses those settings, sends the system instructions and user JSON as separate inputs, and returns decoded JSON. Pass `ParleyParser(settings, transport)` as the `parser` argument to `ItineraryPipeline`. The scheduler, verifier, and approval flow use the same interfaces with either parser.
