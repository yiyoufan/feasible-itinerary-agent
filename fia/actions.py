from collections.abc import Mapping
from dataclasses import dataclass
from secrets import token_urlsafe

from fia.contracts import DelayConfirmationRequired, DelayEvent, RequestError, VerifiedPlan
from fia.pipeline import ItineraryPipeline


class ApprovalError(RequestError):
    pass


@dataclass(frozen=True)
class Draft:
    id: str
    itinerary: VerifiedPlan


@dataclass(frozen=True)
class DelayConfirmation:
    id: str
    event: DelayEvent


class TripSession:
    def __init__(self, pipeline: ItineraryPipeline) -> None:
        self.pipeline = pipeline
        self.approved: VerifiedPlan | None = None
        self.draft: Draft | None = None
        self.pending_delay: DelayConfirmation | None = None

    def propose_plan(self, wishlist: str, must_do: str, confirmations: Mapping[str, str]) -> Draft:
        self.draft = None
        self.pending_delay = None
        itinerary = self.pipeline.plan(wishlist, must_do, confirmations)
        self.draft = Draft(token_urlsafe(18), itinerary)
        return self.draft

    def propose_repair(self, message: str) -> Draft | DelayConfirmation | None:
        if self.approved is None:
            raise ApprovalError("Approve an itinerary before trying a repair.")

        self.draft = None
        self.pending_delay = None
        try:
            itinerary = self.pipeline.repair(self.approved, message)
        except DelayConfirmationRequired as confirmation:
            self.pending_delay = DelayConfirmation(token_urlsafe(18), confirmation.event)
            return self.pending_delay
        return self._draft_repair(itinerary)

    def confirm_delay_only(self, confirmation_id: str) -> Draft | None:
        confirmation = self.pending_delay
        if self.approved is None or confirmation is None or confirmation.id != confirmation_id:
            raise ApprovalError("This request is no longer pending. Preview the repair again.")
        self.pending_delay = None
        return self._draft_repair(self.pipeline.tools.preview_delay(self.approved, confirmation.event))

    def _draft_repair(self, itinerary: VerifiedPlan) -> Draft | None:
        self.draft = Draft(token_urlsafe(18), itinerary) if itinerary.changes else None
        return self.draft

    def approve(self, draft_id: str) -> VerifiedPlan:
        if self.draft is None or draft_id != self.draft.id:
            raise ApprovalError("This draft is no longer available. Create a new preview before approving.")
        self.approved = self.draft.itinerary
        self.draft = None
        self.pending_delay = None
        return self.approved
