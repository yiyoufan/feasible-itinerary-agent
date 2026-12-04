# feasible-itinerary-agent

Plan + Repair trip agent. It turns a traveler's saved places into a multi-day timetable that has passed an independent check, and re-plans the rest of the day when plans break.

Source plan: *Feasible ItineraryAgent — Plan + Repair* (HODLHack, MIT 15.773, Dec 2 2026).

## Docs

- [Team workflow](docs/WORKFLOW.md): roles, build order, git and CI rules, definition of done
- [Decisions](docs/DECISIONS.md): dated log of rule changes

## Run the live travel planner

Use the repository's git-ignored `.env` to set `PARLEY_BASE_URL`, `PARLEY_API_KEY`, and `PARLEY_MODEL` to the values from MIT Parley. Then start the live website from this directory.

```powershell
.\.venv\Scripts\python.exe -m fia.web --live --port 8001
```

If you need to rebuild the repository environment, run `py -m venv .venv` and `.\.venv\Scripts\python.exe -m pip install -r requirements-live.txt`. The live app can also run on Python without OR-Tools using its deterministic scheduler.

On macOS, open the cloned repository folder in VS Code and create a local environment with Python 3.12 or 3.13.

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements-live.txt
cp -n .env.example .env
```

Select `.venv/bin/python` under **Python: Select Interpreter** in VS Code. Set your Parley values in `.env`, then run `./.venv/bin/python -m fia.web --live --port 8001`. Git ignores `.venv` and `.env` so each teammate can create these locally.

Open [http://127.0.0.1:8001](http://127.0.0.1:8001), choose **Try Guadalajara**, and select **Research my trip**. The site parses the travel brief with the configured Parley model. The server dynamically searches Wikivoyage, checks Wikipedia and OpenStreetMap when available, and gets recent route estimates and historical weather. Each proposed visit and stay links to its source. The live mode uses no built-in attraction catalog.

The planner supports up to 14 calendar days including travel. Name the cities in order, or ask to explore a country and the site will select bases from live Wikivoyage city guides. For example, try `14 days in Peru from Boston in March. Include Machu Picchu and local food.` The result reserves a day for each city transfer, with separate hotel dates and local weather for each stay. If the origin is missing, answer with a city, airport, or `local itinerary only` to continue the request. Verify intercity services, arrival times, and prices with the supplier.

Day plans search for recommended visit lengths at the selected stops. Parley chooses from the retrieved excerpts, and the verifier uses the supported durations and travel allowances to check the schedule. Published durations link to their sources. Other durations appear as provisional. Each local leg shows a distance, a suggested mode, and directions. Metro recommendations use mapped lines with an estimated wait. Excursions can link to tours with transport or to separate rail and shuttle options. Open periods show time for rest and nearby activities. Expand **Dinner options** for sourced restaurants.

Use **Revise this itinerary** on a draft or saved trip to replace a city or country or change a selected activity day. Review the resulting draft and choose **Approve revision** to save it. Use **What changed?** for disruptions such as a delay or a closure.

Save an itinerary and select an activity day to preview a delay or report a closure in **What changed?**. The configured Parley model reads each submitted message before the route and schedule checks. A closure preview removes an upcoming optional stop after those checks and awaits approval. Select **Compare versions** or ask `What changed?` to see the differences between itinerary versions. Trips, clarifications, and previews are kept in memory for that browser session. The public data endpoints are suitable for light prototype traffic.

To edit live behavior, use [trip.md](fia/llm/prompts/trip.md) for trip extraction, [route.md](fia/llm/prompts/route.md) for selection among live city candidates, and [intake.py](fia/live/intake.py) for date, origin, and duration rules. [research.py](fia/live/research.py) makes the web provider calls. [system.md](fia/llm/prompts/system.md) and [repair.md](fia/llm/prompts/repair.md) form the live repair prompt. The Lisbon demo uses its own [delay prompt](fia/llm/prompts/delay.md).

Run the six-city website check with `.\.venv\Scripts\python.exe -m fia.live.smoke`. The test calls the configured Parley API and live sources. It checks Guadalajara, Bogotá, Lima, Buenos Aires, Santiago, and Rio de Janeiro, including a saved Guadalajara itinerary and delay repair.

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
