"""Offer the agreed next session to the patient, and remember their answer.

Only the answer is kept here. The patient saves the appointment through the reminders API that
Journey already uses, so there is one place that knows when the next session is.
"""

from pathlib import Path
from threading import Lock
from uuid import UUID

from pydantic import ValidationError

from app.schemas.next_session import NextSessionAnswer, NextSessionOffer
from app.services.actions import ActionService, ActionStorageError
from app.services.next_session import agreed_in_summary
from app.services.session_insights_review import SessionInsightsReviewService


class NextSessionConflictError(Exception):
    """The summary changed, or there is nothing left to answer."""


class NextSessionStorageError(Exception):
    """The saved answer cannot be read or written."""


class NextSessionOffers:
    """One offer per summary. Only the patient's answer is kept here, never the appointment."""

    def __init__(self, directory: Path, reviews: SessionInsightsReviewService) -> None:
        self.directory = directory
        self.reviews = reviews
        self.lock = Lock()

    def current(self, recording_id: UUID) -> NextSessionOffer | None:
        draft = self.reviews.insights_service.load_completed(recording_id)
        if draft is None or draft.result.next_session is None:
            return None
        answer = self._answer(recording_id)
        if answer and answer.draft_id == draft.draft_id:
            return None
        summary = self.reviews.current_summary(recording_id, draft)
        points = [
            item.displayed_text
            for section in summary.sections
            if section.key == "next_time"
            for item in section.items
            if item.displayed_text
        ]
        agreed = agreed_in_summary(draft.result.next_session, points, draft.session_date)
        if agreed is None:
            return None
        return NextSessionOffer(draft_id=draft.draft_id, date=agreed.date, time=agreed.time)

    def settle(self, recording_id: UUID, answer: NextSessionAnswer) -> None:
        with self.lock:
            if self._answer(recording_id) == answer:
                return
            offer = self.current(recording_id)
            if offer is None or offer.draft_id != answer.draft_id:
                raise NextSessionConflictError("Open the latest summary to answer.")
            try:
                ActionService._atomic_write(self._path(recording_id), answer.model_dump())
            except ActionStorageError as error:
                raise NextSessionStorageError("Failed to save the answer") from error

    def _path(self, recording_id: UUID) -> Path:
        return self.directory / f"{recording_id}.next-session.json"

    def _answer(self, recording_id: UUID) -> NextSessionAnswer | None:
        try:
            return NextSessionAnswer.model_validate_json(self._path(recording_id).read_bytes())
        except FileNotFoundError:
            return None
        except (OSError, ValidationError) as error:
            raise NextSessionStorageError("Failed to read the answer") from error
