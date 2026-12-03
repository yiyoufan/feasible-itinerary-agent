from collections.abc import Mapping
from dataclasses import dataclass
from secrets import token_urlsafe

from fia.contracts import RequestError, VerifiedPlan
from fia.pipeline import ItineraryPipeline


class ApprovalError(RequestError):
    pass


@dataclass(frozen=True)
class Draft:
    id: str
    itinerary: VerifiedPlan


class TripSession:
    def __init__(self, pipeline: ItineraryPipeline) -> None:
        self.pipeline = pipeline
        self.approved: VerifiedPlan | None = None
        self.draft: Draft | None = None

    def propose_plan(self, wishlist: str, must_do: str, confirmations: Mapping[str, str]) -> Draft:
        self.draft = None
        itinerary = self.pipeline.plan(wishlist, must_do, confirmations)
        self.draft = Draft(token_urlsafe(18), itinerary)
        return self.draft

    def propose_repair(self, message: str) -> Draft | None:
        if self.approved is None:
            raise ApprovalError("Approve an itinerary before trying a repair.")

        self.draft = None
        itinerary = self.pipeline.repair(self.approved, message)
        if itinerary.changes:
            self.draft = Draft(token_urlsafe(18), itinerary)
        return self.draft

    def approve(self, draft_id: str) -> VerifiedPlan:
        if self.draft is None or draft_id != self.draft.id:
            raise ApprovalError("This draft is no longer available. Create a new preview before approving.")
        self.approved = self.draft.itinerary
        self.draft = None
        return self.approved
