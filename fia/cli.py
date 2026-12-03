import argparse

from fia.actions import Draft, TripSession
from fia.data import load_lisbon
from fia.pipeline import ItineraryPipeline


def smoke() -> None:
    data = load_lisbon()
    session = TripSession(ItineraryPipeline(data))
    draft = session.propose_plan(data.sample_wishlist, data.sample_must_do, {})
    if {notice.code for notice in draft.itinerary.notices} != {"unknown", "closed"}:
        raise SystemExit("Smoke failed: expected a closed place and an unknown place.")
    if {stop.day for stop in draft.itinerary.plan.stops} != set(data.days) or session.approved is not None:
        raise SystemExit("Smoke failed: expected a two-day draft awaiting approval.")
    original = session.approve(draft.id)
    print(f"Plan verified and approved: {len(original.plan.stops)} stops over two days.")

    draft = session.propose_repair(data.sample_delay)
    if not isinstance(draft, Draft) or session.approved != original:
        raise SystemExit("Smoke failed: expected a repair draft with the original trip still active.")
    final = session.approve(draft.id)
    if session.draft is not None or session.approved != final or session.approved == original:
        raise SystemExit("Smoke failed: approval did not commit the repair.")
    print(f"Repair verified and approved: {len(final.changes)} visits shifted.")


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the Feasible Itinerary Agent demo checks.")
    parser.add_argument("command", choices=("smoke",))
    parser.parse_args()
    smoke()


if __name__ == "__main__":
    main()
