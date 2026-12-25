from dataclasses import dataclass
from uuid import UUID

from app.schemas.actions import MoodAction
from app.schemas.agent import Outcome, ReviewTarget
from app.services.actions import ActionNotFoundError, ActionService
from app.services.recording_storage import DEMO_SESSION_SUFFIX
from app.services.session_insights_review import SessionInsightsReviewService


class StaleDraft(Exception):
    pass


@dataclass(frozen=True)
class Schedule:
    """Local verification data. Excluded from the public snapshot and planner input."""

    action_id: UUID
    time: str | None
    zone: str | None
    cadence: str | None
    weekday: int | None

    @classmethod
    def of(cls, action: MoodAction):
        settings = action.settings
        return cls(
            action.id,
            settings.preferred_check_in_time,
            settings.preferred_time_zone,
            settings.cadence,
            settings.weekly_weekday,
        )


@dataclass(frozen=True)
class ReviewState:
    reviewed: bool
    confirmed: bool
    dispositions: tuple[str | None, ...]
    linked: tuple[Schedule, ...]

    @property
    def complete(self) -> bool:
        return self.reviewed and self.confirmed and None not in self.dispositions

    def outcome(self) -> Outcome:
        if None in self.dispositions:
            return "actions_pending"
        if not self.reviewed:
            return "summary_pending"
        if not self.confirmed:
            return "confirmation_pending"
        if len(set(self.dispositions)) == 1:
            return self.dispositions[0]
        return "confirmed"


class ReviewTools:
    """Read only from this guest's current bundled session. Never expose the source text."""

    def __init__(self, actions: ActionService, reviews: SessionInsightsReviewService):
        self.actions = actions
        self.reviews = reviews

    def require_sample(self, recording_id: UUID):
        if not (self.reviews.directory / f"{recording_id}{DEMO_SESSION_SUFFIX}").is_file():
            raise FileNotFoundError

    def candidates(self, target: ReviewTarget) -> list[str]:
        self.require_sample(target.recording_id)
        draft = self.reviews.insights_service.load_completed(target.recording_id)
        if (
            not draft
            or draft.result.status != "draft"
            or draft.draft_id != target.draft_id
            or draft.source_version != target.source_version
        ):
            raise StaleDraft
        # Journey displays at most one activity suggestion.
        result = []
        activity = False
        for candidate in draft.result.action_candidates:
            if candidate.type == "do_enjoyable_or_meaningful_activity":
                if activity:
                    continue
                activity = True
            result.append(candidate.id)
        return result

    def state(self, target: ReviewTarget) -> ReviewState:
        rid = target.recording_id
        candidates = self.candidates(target)
        reviewed = self.reviews.current_summary(rid).status == "reviewed"
        dispositions = []
        linked = []
        for candidate in candidates:
            try:
                review = self.actions.load_candidate_review(rid, candidate)
                dispositions.append(review.disposition)
                if review.disposition == "linked_existing" and isinstance(
                    review.action, MoodAction
                ):
                    linked.append(Schedule.of(review.action))
            except ActionNotFoundError:
                dispositions.append(None)
        confirmed = not candidates
        if candidates and None not in dispositions:
            try:
                self.actions.load_action_review_confirmation(rid)
                confirmed = True
            except ActionNotFoundError:
                pass
        return ReviewState(reviewed, confirmed, tuple(dispositions), tuple(linked))

    def resolve(self, target: ReviewTarget) -> tuple[Outcome, MoodAction | None]:
        results = [
            self.actions.resolve_candidate(target.recording_id, cid)
            for cid in self.candidates(target)
        ]
        pending = [r for r in results if r.status in {"conflict", "already_active", "needs_setup"}]
        if any(r.status == "conflict" for r in pending):
            return "conflict", None
        if len(pending) == 1 and pending[0].status == "already_active":
            action = pending[0].action
            if isinstance(action, MoodAction):
                return "already_active", action
        if pending and all(r.status == "needs_setup" for r in pending):
            return "needs_setup", None
        return "mixed", None

    def schedule(self, match: MoodAction) -> Outcome:
        current = self.actions.load_mood_action(match.id)
        if current.revision != match.revision or current.state != "active":
            return "review_changed"
        return "scheduled" if current.settings.preferred_check_in_time else "unscheduled"
