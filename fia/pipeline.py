from collections.abc import Mapping

from fia.contracts import RequestError, VerifiedPlan
from fia.data import TripData
from fia.llm import FixtureParser, TextParser
from fia.tools import ItineraryTools


MAX_WISHLIST_CHARS = 4_000
MAX_WISHLIST_ENTRIES = 20
MAX_MUST_DO_CHARS = 500
MAX_DELAY_CHARS = 200


class ItineraryPipeline:
    def __init__(self, data: TripData, parser: TextParser | None = None) -> None:
        self.data = data
        self.parser = parser if parser is not None else FixtureParser()
        self.tools = ItineraryTools(data)

    def plan(
        self,
        wishlist: str,
        must_do: str = "",
        confirmations: Mapping[str, str] | None = None,
    ) -> VerifiedPlan:
        if len(wishlist) > MAX_WISHLIST_CHARS or len(must_do) > MAX_MUST_DO_CHARS:
            raise RequestError("Shorten the wishlist or must-do field and try again.")
        entries = self.parser.wishlist_entries(wishlist)
        if not entries:
            raise RequestError("Enter at least one place in your wishlist.")
        if len(entries) > MAX_WISHLIST_ENTRIES:
            raise RequestError(f"Enter up to {MAX_WISHLIST_ENTRIES} places, one per line.")

        resolved = self.tools.resolve_places(entries, must_do, confirmations or {})
        return self.tools.build_verified_plan(resolved)

    def repair(self, approved: VerifiedPlan, message: str) -> VerifiedPlan:
        if len(message) > MAX_DELAY_CHARS:
            raise RequestError("Describe the delay in 200 characters or fewer.")
        return self.tools.preview_delay(approved, self.parser.delay_event(message))
