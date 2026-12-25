"""One short, grounded reason for a reminder that is already due.

The reminder services decide which reminder is due and whether it is published. They ask here for a
sentence just before publishing and always have neutral wording to show instead.
"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import ActivityAction, PracticeAction, TodoAction
from app.schemas.reminder_context import (
    MAX_CONTEXT_ATTEMPTS,
    ReminderContextOutcome,
    ReminderContextRecord,
)
from app.services.actions import (
    ActionError,
    ActionNotFoundError,
    ActionService,
    ActionStorageError,
)
from app.services.mood_preparation import latest_reviewed_session
from app.services.reminder_grounding import UngroundedReminderError, grounded_text, is_sensitive
from app.services.session_insights_review import InsightsReviewError, SessionInsightsReviewService
from app.services.transcription import MoodPreparationProviderError, OpenAIMoodPreparationGenerator

logger = get_logger("services.reminder_context")
PROMPT = "reminder_context_v1.txt"
ACTION_CONTEXT = "You added this to your plan. Ready to take that step?"
SESSION_CONTEXT = "Take a moment to review what you want to bring."
# Two provider requests have to finish before the reminder's delivery window closes.
MIN_TIME_LEFT = timedelta(minutes=1)
# A summary point is about 15 words. Longer edited text is left out instead of being cut.
MAX_SOURCE_LENGTH = 500

type RemindedAction = ActivityAction | PracticeAction | TodoAction


@dataclass(frozen=True)
class ReminderSources:
    recording_id: UUID
    step: str
    quotes: tuple[str, ...]

    def payload(self) -> dict[str, object]:
        step = {"step": self.step} if self.step else {}
        return {**step, "sources": list(self.quotes)}

    @property
    def fingerprint(self) -> str:
        content = json.dumps([PROMPT, self.payload()], ensure_ascii=False)
        return hashlib.sha256(content.encode()).hexdigest()


class ReminderContextService:
    def __init__(
        self,
        actions: ActionService,
        reviews: SessionInsightsReviewService,
        generator: OpenAIMoodPreparationGenerator,
        *,
        enabled: bool,
    ) -> None:
        self.actions = actions
        self.reviews = reviews
        self.generator = generator
        self.enabled = enabled
        self.prompt = (Path(__file__).resolve().parents[1] / "prompts" / PROMPT).read_text(
            encoding="utf-8"
        )
        self.lock = Lock()

    def prepare_action(
        self, action: RemindedAction, reminder_id: UUID, time_left: timedelta
    ) -> None:
        def still_exists() -> bool:
            try:
                return self.actions.load_action(action.id).id == action.id
            except ActionNotFoundError:
                return False

        self._prepare(
            self._action_path(action.id),
            reminder_id,
            lambda: self._action_sources(action),
            time_left,
            still_exists,
        )

    def action_context(self, action: RemindedAction, reminder_id: UUID) -> str:
        path = self._action_path(action.id)
        return self._text(path, reminder_id, lambda: self._action_sources(action)) or ACTION_CONTEXT

    def prepare_session(
        self,
        reminder_id: UUID,
        now: datetime,
        zone: ZoneInfo,
        time_left: timedelta,
        still_current: Callable[[], bool],
    ) -> None:
        day = now.astimezone(zone).date()
        self._prepare(
            self._session_path,
            reminder_id,
            lambda: self._session_sources(day, zone),
            time_left,
            still_current,
        )

    def session_context(self, reminder_id: UUID, now: datetime, zone: ZoneInfo) -> str:
        day = now.astimezone(zone).date()
        text = self._text(self._session_path, reminder_id, lambda: self._session_sources(day, zone))
        return text or SESSION_CONTEXT

    def _action_path(self, action_id: UUID) -> Path:
        # Deleting an action removes this directory.
        return self.actions.reminders_directory / str(action_id) / "context.json"

    @property
    def _session_path(self) -> Path:
        return self.actions.root / "session-reminder-context.json"

    def _action_sources(self, action: RemindedAction) -> ReminderSources | None:
        settings = action.settings
        if isinstance(action, TodoAction):
            name = action.title
        elif isinstance(action, ActivityAction):
            name = settings.agreed_activity
        else:
            name = settings.technique
        # Later lines hold the person's private notes for the task.
        task = settings.exact_task.strip().partition("\n")[0]
        step = ". ".join(dict.fromkeys(part for part in (name, task) if part))
        if is_sensitive(step):
            return None
        return self._sources(
            action.recording_id, step, [action.source_excerpt, *self._agreements(action)]
        )

    def _agreements(self, action: RemindedAction) -> list[str]:
        """The reviewed summary points that describe only this action."""
        try:
            confirmation, plan = self.actions.load_confirmed_plan(action.recording_id)
            review = self.reviews.load(action.recording_id)
        except (ActionError, InsightsReviewError):
            return []
        draft = self.actions.insights_service.load_completed(action.recording_id)
        if draft is None or not draft.draft_id == confirmation.draft_id == review.draft_id:
            return []
        candidates = [[candidate.id] for candidate, item in plan if item.id == action.id]
        item_ids = {
            bullet.item_id
            for section in draft.response().result.sections
            if section.key == "agreements"
            for bullet in section.bullets
            if bullet.candidate_ids in candidates
        }
        return [
            item.displayed_text
            for section in review.sections
            for item in section.items
            if item.item_id in item_ids and item.disposition != "removed" and item.displayed_text
        ]

    def _session_sources(self, day: date, zone: ZoneInfo) -> ReminderSources | None:
        """What the person's latest reviewed summary says they want to bring."""
        latest = latest_reviewed_session(self.reviews, self.actions.insights_service, day, zone)
        if latest is None:
            return None
        _, _, recording_id, _, review = latest
        return self._sources(
            UUID(recording_id),
            "",
            [
                item.displayed_text
                for section in review.sections
                if section.key == "next_time"
                for item in section.items
                if item.disposition != "removed" and item.displayed_text
            ],
        )

    @staticmethod
    def _sources(recording_id: UUID, step: str, quotes: list[str]) -> ReminderSources | None:
        usable = tuple(
            dict.fromkeys(
                quote
                for quote in quotes
                if len(quote) <= MAX_SOURCE_LENGTH and not is_sensitive(quote)
            )
        )
        return ReminderSources(recording_id, step, usable) if usable else None

    def _load(self, path: Path) -> ReminderContextRecord | None:
        if not path.is_file():
            return None
        try:
            return self.actions._load_model(
                path, ReminderContextRecord, "Failed to load reminder context"
            )
        except ActionStorageError:
            logger.warning("event=reminder_context_unreadable")
            return None

    def _save(
        self, path: Path, record: ReminderContextRecord, still_current: Callable[[], bool]
    ) -> bool:
        with self.actions._mutation_lock:
            if not still_current():
                return False
            self.actions._atomic_write(path, record.model_dump(mode="json"))
            return True

    def _text(
        self, path: Path, reminder_id: UUID, sources: Callable[[], ReminderSources | None]
    ) -> str | None:
        """The saved sentence, unless anything it was based on has changed since."""
        if not self.enabled:
            return None
        try:
            record = self._load(path)
            if record is None or record.reminder_id != reminder_id or record.text is None:
                return None
            current = sources()
            return record.text if current and current.fingerprint == record.fingerprint else None
        except Exception as error:
            logger.warning("event=reminder_context_read_failed error_type=%s", type(error).__name__)
            return None

    def _prepare(
        self,
        path: Path,
        reminder_id: UUID,
        sources: Callable[[], ReminderSources | None],
        time_left: timedelta,
        still_current: Callable[[], bool],
    ) -> None:
        if not self.enabled or time_left < MIN_TIME_LEFT:
            return
        try:
            with self.lock:
                current = sources()
                if current:
                    self._write(path, reminder_id, current, still_current)
        except Exception as error:
            # The reminder is due either way. The card falls back to neutral wording.
            logger.warning(
                "event=reminder_context_failed reminder_id=%s error_type=%s",
                reminder_id,
                type(error).__name__,
            )

    def _write(
        self,
        path: Path,
        reminder_id: UUID,
        sources: ReminderSources,
        still_current: Callable[[], bool],
    ) -> None:
        previous = self._load(path)
        same = previous is not None and previous.reminder_id == reminder_id
        if same and previous.outcome and previous.fingerprint == sources.fingerprint:
            return
        payload = sources.payload()
        if not same and previous and previous.text:
            payload["previous_text"] = previous.text
        attempts = previous.provider_attempts if same else 0
        while attempts < MAX_CONTEXT_ATTEMPTS:
            attempts += 1
            record = ReminderContextRecord(
                reminder_id=reminder_id,
                recording_id=sources.recording_id,
                fingerprint=sources.fingerprint,
                provider_attempts=attempts,
            )
            # Count the request before sending it, so a restart cannot repeat it without limit.
            if not self._save(path, record, still_current):
                return
            outcome, text, correction = self._generate(sources, payload)
            finished = outcome != "invalid_response" or attempts == MAX_CONTEXT_ATTEMPTS
            if finished:
                record = record.model_copy(update={"outcome": outcome, "text": text})
                self._save(path, record, still_current)
            logger.info(
                "event=reminder_context_prepared reminder_id=%s recording_id=%s outcome=%s "
                "attempt=%s",
                reminder_id,
                sources.recording_id,
                outcome,
                attempts,
            )
            if finished:
                return
            payload["correction"] = correction

    def _generate(
        self, sources: ReminderSources, payload: dict[str, object]
    ) -> tuple[ReminderContextOutcome, str | None, str | None]:
        try:
            reply = self.generator.generate_reminder_context(
                sources.recording_id, self.prompt, payload
            )
            text = grounded_text(reply, sources.quotes, step=sources.step)
        except MoodPreparationProviderError as error:
            return error.reason, None, "Return the reason and text fields."
        except UngroundedReminderError as error:
            return "invalid_response", None, str(error)
        return ("ready" if text else "nothing_to_add"), text, None
