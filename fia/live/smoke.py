"""Exercise the live providers and scheduler without saving a trip."""

import argparse
import json
import sys
from datetime import date
from http.client import HTTPConnection
from pathlib import Path
from threading import Thread

from fia.contracts import RequestError
from fia.llm.parley import ParleySettings
from fia.web import DemoServer


GUADALAJARA = (
    "I want to fly Boston to Guadalajara, Mexico, in February 2027, arriving Thursday or Friday and "
    "returning Sunday. Find me comfortable, clean accommodation near transit at up to $50 nightly. "
    "I want one day of city landmarks and a rental car for one day of nature outside the city, "
    "with an $80 total rental budget and a possible airport return. Give me a concrete trip plan "
    "with hotel, flight and car search links and historical weather."
)
_CITIES = ("Guadalajara, Mexico", "Bogotá, Colombia", "Lima, Peru", "Buenos Aires, Argentina", "Santiago, Chile", "Rio de Janeiro, Brazil")


def _request(port: int, path: str, payload: dict | None = None, cookie: str = "") -> tuple[dict, str]:
    headers = {"Cookie": cookie} if cookie else {}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload)
    connection = HTTPConnection("127.0.0.1", port, timeout=125)
    try:
        connection.request("POST" if payload is not None else "GET", path, body, headers)
        response = connection.getresponse()
        state = json.load(response)
        if response.status != 200:
            raise RequestError(state.get("message", f"Server returned HTTP {response.status}."))
        return state, (response.getheader("Set-Cookie") or cookie).split(";", 1)[0]
    finally:
        connection.close()


def _test_city(port: int, city: str, prompt: str, airport_test: bool) -> None:
    print(f"Researching {city}", flush=True)
    state, cookie = _request(port, "/api/plan", {"message": prompt})
    draft = state["state"]["draft"]
    result = draft["trip"]
    counts = [len(day["stops"]) for day in result["days"]]
    if len(counts) != 2 or not all(counts) or not result["hotels"] or not result["weather"]:
        raise RequestError(f"Incomplete result: days={counts}, hotels={len(result['hotels'])}, history={bool(result['weather'])}.")
    if airport_test:
        transfers = result["transfers"]
        if not transfers or not transfers[0].get("terminal") or not result["offers"] or date.fromisoformat(result["departure"]).weekday() != 6:
            raise RequestError("Guadalajara is missing the Sunday airport deadline or search links.")
        _request(port, "/api/approve", {"draft_id": draft["id"]}, cookie)
        repaired, _ = _request(port, "/api/repair", {"day": result["days"][0]["date"], "message": "We're running 30 minutes late."}, cookie)
        proposal = repaired["state"]["draft"]["trip"]
        if not proposal["changes"] or proposal["transfers"] != transfers:
            raise RequestError("The Guadalajara repair did not preserve the airport deadline.")
        print(f"  Sunday airport deadline {transfers[0]['terminal']} preserved through repair.", flush=True)
    print(f"  PASS {result['arrival']} to {result['departure']} | days {counts} | {len(result['hotels'])} hotels | {result['weather']['days']} historical days", flush=True)
    print("  " + " / ".join(f"{day['label']}: {day['optimizer']}" for day in result["days"]), flush=True)
    print("  Stops: " + " / ".join(", ".join(stop["name"] for stop in day["stops"]) for day in result["days"]), flush=True)
    for warning in result["warnings"]:
        print(f"  {warning}", flush=True)


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    cli = argparse.ArgumentParser(description="Test live research and planning in six Latin American cities.")
    cli.add_argument("--only", action="append", choices=_CITIES, help="Select a city check. Repeat to select several.")
    args = cli.parse_args()
    try:
        settings = ParleySettings.from_environment(Path(__file__).resolve().parents[2] / ".env")
    except ValueError as error:
        cli.error(str(error))
    failed = []
    with DemoServer(0, live_settings=settings) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            for number, city in enumerate(_CITIES):
                if args.only and city not in args.only:
                    continue
                prompt = GUADALAJARA if number == 0 else (
                    f"Plan a local itinerary only for two full activity days in {city} in February 2027. I like landmarks and museums. "
                    "Suggest a centrally located hotel near transit up to $70 per night and check historical weather."
                )
                try:
                    _test_city(server.server_port, city, prompt, airport_test=number == 0)
                except (RequestError, OSError) as error:
                    print(f"  FAIL {error}", flush=True)
                    failed.append(city)
        finally:
            server.shutdown()
            worker.join(5)
    if failed:
        raise SystemExit(f"Live test incomplete in {len(failed)} cities.")


if __name__ == "__main__":
    main()
