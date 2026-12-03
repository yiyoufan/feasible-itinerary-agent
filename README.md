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

The fixture includes **Old Alfama Square** as an alias for **Largo do Chafariz de Dentro** and uses the Carmo Archaeological Museum's published winter hours for the two demo dates. [Alfama square guide](https://www.crystalcruises.com/story/lisbon-port-guide) · [Carmo visitor information](https://www.museuarqueologicodocarmo.pt/info_en.html)

## Smoke run and tests

```powershell
py -m fia.cli smoke
py -m unittest discover -s tests -v
```

## Run with Parley

Fill in the repository's git-ignored `.env` using [.env.example](.env.example). Use the exact API model ID from the Parley portal for GPT-6 Luna.

```dotenv
PARLEY_BASE_URL=https://parley.api.mit.edu/v1
PARLEY_API_KEY=your_parley_api_key
PARLEY_MODEL=your_exact_model_id
```

```powershell
py -m fia.web --parser parley
```

The server loads `.env` in Parley mode, with process environment variables taking precedence. The [Parley client](fia/llm/parley.py) sends an OpenAI-compatible Chat Completions request with separate system and user messages. The `Parley parser` badge identifies this mode. Plain `py -m fia.web` uses the fixture parser.

The versioned [prompts](fia/llm/prompts) extract verbatim wishlist entries or a delay with its source phrase. Python checks the response against the input before it calls the [itinerary tools](fia/tools.py). Try “We got held up at breakfast for half an hour” on the sample trip. The preview shows the interpreted 30-minute delay and the two verified changes. A mixed delay and weather or closure request asks you whether to preview the delay alone, then the resulting repair awaits its own approval.
