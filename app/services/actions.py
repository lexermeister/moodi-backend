import json
import os
import re
import shutil
from collections.abc import Callable
from contextlib import AbstractContextManager, suppress
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import RLock
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from app.core.logging import get_logger
from app.schemas.action_schedule import ActionSchedule, ActionScheduleUpdate, CustomActionAlert
from app.schemas.actions import (
    Action,
    ActionReviewConfirmationRequest,
    ActionReviewConfirmationResponse,
    ActivityAction,
    ActivityActionSettings,
    AmendMoodEntryRequest,
    ConfirmMoodEntryRequest,
    MoodAction,
    MoodCandidateResolutionResponse,
    MoodCandidateReviewRequest,
    MoodCandidateReviewResponse,
    MoodEntry,
    MoodEntryRevision,
    MoodEntryValues,
    PracticeAction,
    PracticeActionSettings,
    RecordMoodActionSettings,
    SaveMoodEntryDraftRequest,
    SaveTodoOutcomeRequest,
    TodoAction,
    TodoActionSettings,
    TodoDueDateRequest,
    TodoOccurrenceCompletion,
    TodoOutcome,
    TodoOutcomeValues,
)
from app.schemas.crisis import legacy_crisis_kind
from app.schemas.mood_preparation import MoodPreparation, MoodReflection, MoodSummary
from app.schemas.mood_reminders import (
    LegacyMoodReminderOccurrence,
    MoodReminderOccurrence,
    MoodScheduleUpdate,
    StoredMoodReminder,
    StoredMoodReminderRecord,
    mood_reminder_id,
)
from app.schemas.reminders import (
    PublishedRecurringReminder,
    RecurringReminderRecord,
    RecurringReminderRule,
    RecurringReminderUpdate,
    ReminderCategory,
    ReminderPreferences,
    TodoReminder,
    TodoReminderRule,
    TodoReminderUpdate,
)
from app.schemas.session_insights import (
    ActionCandidate,
    EnjoyableActivityCandidate,
    PracticeCandidate,
    RecordMoodCandidate,
    TodoCandidate,
)
from app.services.action_schedule import alert_occurrence, occurrence_schedule, one_off_alert
from app.services.mood_schedule import mood_occurs_on, reminder_schedule, schedule_dates
from app.services.reminder_scheduler import DELIVERY_WINDOW, one_off_window
from app.services.session_insights import CompletedSessionInsights, SessionInsightsService

logger = get_logger("services.actions")


class ActionError(Exception):
    """Base error raised by the Actions storage and validation boundary."""


class ActionNotFoundError(ActionError):
    """Raised when an Action or mood entry does not exist."""


class ActionConflictError(ActionError):
    """Raised when a write conflicts with newer reviewed state."""


class ActionValidationError(ActionError):
    """Raised when reviewed input violates the Action configuration."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class ActionStorageError(ActionError):
    """Raised when an Action file cannot be durably read or written."""


class ActionService:
    def __init__(
        self,
        directory: Path,
        insights_service: SessionInsightsService,
        content_lock: AbstractContextManager | None = None,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.now = now or (lambda: datetime.now(UTC))
        self.root = directory / "actions"
        self.actions_directory = self.root / "records"
        self.reviews_directory = self.root / "reviews"
        self.confirmations_directory = self.root / "confirmations"
        self.entries_directory = self.root / "entries"
        self.reminders_directory = self.root / "reminders"
        self.deletions_directory = self.root / ".deleting"
        self.insights_service = insights_service
        self._mutation_lock = content_lock or RLock()

    def prepare(self) -> None:
        self.actions_directory.mkdir(parents=True, exist_ok=True)
        self.reviews_directory.mkdir(parents=True, exist_ok=True)
        self.confirmations_directory.mkdir(parents=True, exist_ok=True)
        self.entries_directory.mkdir(parents=True, exist_ok=True)
        self.reminders_directory.mkdir(parents=True, exist_ok=True)
        self.deletions_directory.mkdir(parents=True, exist_ok=True)
        self._recover_pending_deletions()

    def review_candidate(
        self,
        recording_id: UUID,
        candidate_id: str,
        request: MoodCandidateReviewRequest,
    ) -> MoodCandidateReviewResponse:
        with self._mutation_lock:
            return self._review_candidate(recording_id, candidate_id, request)

    def _review_candidate(
        self,
        recording_id: UUID,
        candidate_id: str,
        request: MoodCandidateReviewRequest,
    ) -> MoodCandidateReviewResponse:
        self.prepare()
        if re.fullmatch(r"C\d+", candidate_id) is None:
            raise ActionNotFoundError("Record mood candidate was not found")

        draft = self._load_current_draft(recording_id)
        if request.draft_id != draft.draft_id or request.source_version != draft.source_version:
            raise ActionConflictError(
                "Session insights changed; review the latest candidate before saving"
            )
        candidate = next(
            (item for item in draft.result.action_candidates if item.id == candidate_id),
            None,
        )
        if candidate is None:
            raise ActionNotFoundError("Record mood candidate was not found")
        if not isinstance(candidate, RecordMoodCandidate):
            return self._review_task_candidate(recording_id, candidate, draft, request)
        if request.settings is not None and not isinstance(
            request.settings, RecordMoodActionSettings
        ):
            raise ActionValidationError(
                "Mood settings are required", reason="invalid_settings_type"
            )

        existing = self._load_review(recording_id, candidate_id)
        if existing is not None:
            if (
                existing.draft_id != request.draft_id
                or existing.source_version != request.source_version
            ):
                raise ActionConflictError(
                    "The candidate was already reviewed from a different insights draft"
                )
            requested_dispositions = (
                {"activated", "linked_existing"}
                if request.disposition == "activate"
                else {"rejected"}
            )
            if existing.disposition not in requested_dispositions:
                raise ActionConflictError("The candidate has already been reviewed")
            if (
                request.disposition == "activate"
                and existing.action is not None
                and request.settings is not None
                and (
                    (
                        request.schedule is not None
                        and existing.disposition == "activated"
                        and existing.action.schedule != request.schedule
                    )
                    or set(request.settings.what_to_record)
                    != set(existing.action.settings.what_to_record)
                    or (
                        existing.disposition == "activated"
                        and request.schedule is None
                        and (
                            request.settings.cadence != existing.action.settings.cadence
                            or request.settings.duration_kind
                            != existing.action.settings.duration_kind
                            or request.settings.duration_days
                            != existing.action.settings.duration_days
                            or request.settings.weekly_weekday
                            != existing.action.settings.weekly_weekday
                            or request.settings.preferred_check_in_time
                            != existing.action.settings.preferred_check_in_time
                            or request.settings.preferred_time_zone
                            != existing.action.settings.preferred_time_zone
                        )
                    )
                )
            ):
                raise ActionConflictError("This candidate was activated with different settings")
            return self._review_with_current_action(existing)

        reviewed_at = self.now()
        action: MoodAction | None = None
        review_disposition = "rejected"
        if request.disposition == "activate":
            settings = request.settings
            if settings is None:
                raise ActionValidationError(
                    "Activation requires reviewed settings",
                    reason="missing_reviewed_settings",
                )
            if request.schedule is not None:
                self._validate_action_schedule("record_mood", request.schedule, reviewed_at)
                if (
                    request.schedule.alert != "off"
                    and settings.configuration.input_kind != "numeric_0_10"
                ):
                    raise ActionConflictError("Reminders are unavailable for this mood scale.")
                settings = self._mood_schedule_settings(settings, request.schedule)
            start_date = (
                None
                if settings.duration_kind == "unscheduled"
                else settings.start_date
                or (
                    reviewed_at.astimezone(ZoneInfo(settings.preferred_time_zone)).date()
                    if settings.preferred_time_zone
                    else reviewed_at.date()
                )
            )
            if settings.duration_kind in ("ongoing", "unscheduled"):
                end_date = None
            else:
                if settings.duration_days is None:
                    raise ActionValidationError(
                        "Fixed Actions require a duration",
                        reason="missing_duration",
                    )
                end_date = settings.end_date or start_date + timedelta(
                    days=settings.duration_days - 1
                )
            settings = settings.model_copy(
                update={
                    "start_date": start_date,
                    "end_date": end_date,
                }
            )
            settings = RecordMoodActionSettings.model_validate(settings.model_dump())
            self._validate_reviewed_settings(candidate, settings)
            finite_plan = (
                candidate.suggested_schedule is not None
                and candidate.suggested_schedule.duration_days is not None
                and settings.duration_kind == "fixed"
            )
            if request.schedule is not None:
                finite_plan = settings.duration_kind == "fixed"
            ongoing_action = None if finite_plan else self._find_active_ongoing_action()
            if ongoing_action is not None:
                if not self._candidate_matches_action(candidate, ongoing_action):
                    raise ActionConflictError(
                        "An active Record mood Action uses a different mood scale"
                    )
                if candidate.source_ids:
                    schedule_fields = {
                        "start_date",
                        "end_date",
                        "duration_kind",
                        "duration_days",
                        "preferred_check_in_time",
                        "preferred_time_zone",
                        "schedule_origin",
                        "cadence",
                        "weekly_weekday",
                    }
                    settings = settings.model_copy(
                        update=ongoing_action.settings.model_dump(include=schedule_fields)
                    )
                else:
                    settings = ongoing_action.settings.model_copy(
                        update={"what_to_record": settings.what_to_record}
                    )
                settings = RecordMoodActionSettings.model_validate(settings.model_dump())
                action = ongoing_action
                if action.settings != settings:
                    action = action.model_copy(
                        update={"settings": settings, "revision": action.revision + 1}
                    )
                    self._atomic_write(self._action_path(action.id), action.model_dump(mode="json"))
                review_disposition = "linked_existing"
            else:
                action_id = uuid5(
                    NAMESPACE_URL,
                    f"moodi:{recording_id}:{draft.source_version}:{candidate_id}",
                )
                action = MoodAction(
                    id=action_id,
                    type="record_mood",
                    state="active",
                    recording_id=recording_id,
                    transcript_version=draft.source_version,
                    candidate_id=candidate_id,
                    source_ids=candidate.source_ids,
                    source_excerpt=candidate.source_excerpt,
                    settings=settings,
                    created_at=reviewed_at,
                    revision=1,
                    schedule=request.schedule,
                    time_required=self._time_required(candidate, request.schedule),
                    reminders_enabled=request.schedule is not None
                    and request.schedule.alert != "off",
                )
                existing_action = self._load_action_if_present(action.id)
                if existing_action is None:
                    self._atomic_write(self._action_path(action.id), action.model_dump(mode="json"))
                elif (
                    existing_action.recording_id != recording_id
                    or existing_action.transcript_version != draft.source_version
                    or existing_action.candidate_id != candidate_id
                    or existing_action.settings != settings
                    or existing_action.schedule != request.schedule
                ):
                    raise ActionConflictError("A different Action already uses this candidate")
                else:
                    action = existing_action
                review_disposition = "activated"

        review = MoodCandidateReviewResponse(
            recording_id=recording_id,
            candidate_id=candidate_id,
            draft_id=draft.draft_id,
            source_version=draft.source_version,
            disposition=review_disposition,
            reviewed_at=reviewed_at,
            action=action,
        )
        self._atomic_write(
            self._review_path(recording_id, candidate_id),
            review.model_dump(mode="json"),
        )
        return review

    def _review_task_candidate(
        self,
        recording_id: UUID,
        candidate: EnjoyableActivityCandidate | PracticeCandidate | TodoCandidate,
        draft: CompletedSessionInsights,
        request: MoodCandidateReviewRequest,
    ) -> MoodCandidateReviewResponse:
        extra = {}
        if isinstance(candidate, PracticeCandidate):
            settings_model = PracticeActionSettings
            action_model = PracticeAction
            assignment_fields = (
                "exact_task",
                "technique",
                "resource_url",
                "duration_minutes",
                "repetitions",
                "limits",
            )
        elif isinstance(candidate, EnjoyableActivityCandidate):
            settings_model = ActivityActionSettings
            action_model = ActivityAction
            assignment_fields = ("exact_task", "assignment_kind", "agreed_activity")
            extra = {
                "agreed_frequency": candidate.frequency,
                "agreed_timing": candidate.timing,
                "agreed_reference_period": candidate.reference_period,
                "activity_mentions": candidate.activity_mentions,
            }
        else:
            settings_model = TodoActionSettings
            action_model = TodoAction
            assignment_fields = ()
            extra = {"agreed_timing": candidate.timing}

        existing = self._load_draft_candidate_review(recording_id, draft, candidate)
        if existing is not None:
            if (
                existing.draft_id != draft.draft_id
                or existing.source_version != draft.source_version
            ):
                raise ActionConflictError(
                    "The candidate was already reviewed from a different insights draft"
                )
            if request.disposition == "reject" and existing.disposition == "rejected":
                return existing
            if request.disposition == "activate" and existing.disposition == "activated":
                if (
                    not isinstance(request.settings, settings_model)
                    or not isinstance(existing.action, action_model)
                    or request.settings != existing.action.settings
                    or (
                        request.schedule is not None
                        and request.schedule != existing.action.schedule
                    )
                ):
                    raise ActionConflictError("The Action was activated with different settings")
                current = self._review_with_current_action(existing)
                if request.reminder is not None and not self._task_reminder_matches(
                    current.action, request.reminder
                ):
                    raise ActionConflictError(
                        "This action was already added. Reopen its reminder to make changes."
                    )
                return current
            raise ActionConflictError("The candidate has already been reviewed")

        action_id = (
            self._todo_action_id(recording_id, draft.source_version, candidate)
            if isinstance(candidate, TodoCandidate)
            else uuid5(NAMESPACE_URL, f"moodi:{recording_id}:{draft.source_version}:{candidate.id}")
        )
        reviewed_at = self.now()
        action: ActivityAction | PracticeAction | TodoAction | None = None
        reminder_path = self._recurring_reminder_path(action_id)
        if request.disposition == "activate":
            settings = request.settings
            if not isinstance(settings, settings_model):
                raise ActionValidationError(
                    "Settings for this Action are required", reason="invalid_settings_type"
                )
            if any(getattr(settings, key) != getattr(candidate, key) for key in assignment_fields):
                raise ActionValidationError(
                    "The agreed assignment cannot be changed during setup",
                    reason="agreed_assignment_changed",
                )
            time_required = self._time_required(candidate, request.schedule)
            if request.schedule is not None:
                self._validate_action_schedule(candidate.type, request.schedule, reviewed_at)
            if isinstance(candidate, TodoCandidate) and isinstance(settings, TodoActionSettings):
                if request.schedule is not None:
                    settings = settings.model_copy(update={"due_date": request.schedule.date})
                extra["title"] = settings.title or candidate.title
            action = action_model(
                id=action_id,
                type=candidate.type,
                state="active",
                recording_id=recording_id,
                transcript_version=draft.source_version,
                candidate_id=candidate.id,
                source_ids=candidate.source_ids,
                source_excerpt=candidate.source_excerpt,
                **extra,
                schedule=request.schedule,
                time_required=time_required,
                settings=settings,
                created_at=reviewed_at,
                revision=1,
            )
            prior = self._load_action_if_present(action_id)
            if prior is not None:
                if (
                    not isinstance(prior, action_model)
                    or prior.recording_id != recording_id
                    or prior.transcript_version != draft.source_version
                    or (
                        not isinstance(candidate, TodoCandidate)
                        and (prior.candidate_id != candidate.id or prior.settings != settings)
                    )
                ):
                    raise ActionConflictError("A different Action already uses this candidate")
                if prior.settings == settings and prior.schedule == request.schedule:
                    action = prior
            # The review is committed last. Until then a retry may replace a staged rule,
            # and confirmation, Settings and delivery cannot use it.
            rule = request.reminder
            if isinstance(action, TodoAction) and request.schedule is not None:
                action = action.model_copy(
                    update={"reminder": self._scheduled_todo_reminder(action, request.schedule)}
                )
            elif isinstance(action, TodoAction):
                if not self._task_reminder_matches(action, rule):
                    if isinstance(rule, TodoReminderRule) and rule.state == "enabled":
                        self._validate_todo_reminder_time(rule, reviewed_at)
                    reminder = TodoReminder(**rule.model_dump(), id=uuid4()) if rule else None
                    action = action.model_copy(update={"reminder": reminder})
            elif isinstance(rule, RecurringReminderRule):
                if not self._task_reminder_matches(action, rule):
                    record = RecurringReminderRecord(rule=rule, revision=1)
                    self._atomic_write(reminder_path, record.model_dump(mode="json"))
            else:
                self._discard_unreviewed_file(reminder_path)
            if action is not prior:
                self._atomic_write(self._action_path(action.id), action.model_dump(mode="json"))
        else:
            self._discard_unreviewed_file(reminder_path)
            self._discard_unreviewed_file(self._action_path(action_id))
        review = MoodCandidateReviewResponse(
            recording_id=recording_id,
            candidate_id=candidate.id,
            draft_id=draft.draft_id,
            source_version=draft.source_version,
            disposition="activated" if action is not None else "rejected",
            reviewed_at=reviewed_at,
            action=action,
        )
        self._atomic_write(
            self._review_path(
                recording_id,
                self._candidate_review_key(recording_id, draft.source_version, candidate),
            ),
            review.model_dump(mode="json", exclude={"action": {"reminder"}}),
        )
        return review

    @staticmethod
    def _discard_unreviewed_file(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            raise ActionStorageError("Failed to discard incomplete action setup") from error

    def _task_reminder_matches(
        self, action: Action | None, rule: TodoReminderRule | RecurringReminderRule | None
    ) -> bool:
        if isinstance(action, TodoAction):
            return self._todo_reminder_rule(action.reminder) == rule
        if isinstance(action, (ActivityAction, PracticeAction)):
            record = self.load_recurring_reminder(action.id)
            return (record.rule if record else None) == rule
        return False

    def resolve_candidate(
        self, recording_id: UUID, candidate_id: str
    ) -> MoodCandidateResolutionResponse:
        with self._mutation_lock:
            self.prepare()
            if re.fullmatch(r"C\d+", candidate_id) is None:
                raise ActionNotFoundError("Record mood candidate was not found")
            draft = self._load_current_draft(recording_id)
            candidate = next(
                (item for item in draft.result.action_candidates if item.id == candidate_id),
                None,
            )
            if candidate is None:
                raise ActionNotFoundError("Record mood candidate was not found")

            review = self._load_draft_candidate_review(recording_id, draft, candidate)
            if review is not None:
                if (
                    review.draft_id != draft.draft_id
                    or review.source_version != draft.source_version
                ):
                    raise ActionConflictError(
                        "Session insights changed; review the latest candidate"
                    )
                return MoodCandidateResolutionResponse(
                    recording_id=recording_id,
                    candidate_id=candidate_id,
                    draft_id=draft.draft_id,
                    source_version=draft.source_version,
                    status=review.disposition,
                    action=self._review_with_current_action(review).action,
                )

            if not isinstance(candidate, RecordMoodCandidate):
                return MoodCandidateResolutionResponse(
                    recording_id=recording_id,
                    candidate_id=candidate_id,
                    draft_id=draft.draft_id,
                    source_version=draft.source_version,
                    status="needs_setup",
                    action=None,
                )

            finite_plan = (
                candidate.suggested_schedule is not None
                and candidate.suggested_schedule.duration_days is not None
            )
            ongoing_action = None if finite_plan else self._find_active_ongoing_action()
            if ongoing_action is None:
                return MoodCandidateResolutionResponse(
                    recording_id=recording_id,
                    candidate_id=candidate_id,
                    draft_id=draft.draft_id,
                    source_version=draft.source_version,
                    status="needs_setup",
                    action=None,
                )
            compatible = self._candidate_matches_action(candidate, ongoing_action)
            return MoodCandidateResolutionResponse(
                recording_id=recording_id,
                candidate_id=candidate_id,
                draft_id=draft.draft_id,
                source_version=draft.source_version,
                status="already_active" if compatible else "conflict",
                action=ongoing_action,
                reason=None if compatible else "incompatible_ongoing_action",
            )

    def load_candidate_review(
        self, recording_id: UUID, candidate_id: str
    ) -> MoodCandidateReviewResponse:
        self._recover_pending_deletions()
        draft = self._load_current_draft(recording_id)
        candidate = next(
            (item for item in draft.result.action_candidates if item.id == candidate_id), None
        )
        review = (
            self._load_draft_candidate_review(recording_id, draft, candidate)
            if candidate is not None
            else self._load_review(recording_id, candidate_id)
        )
        if review is None:
            raise ActionNotFoundError("Action candidate review was not found")
        if review.draft_id != draft.draft_id or review.source_version != draft.source_version:
            raise ActionConflictError("Session insights changed; review the latest candidate")
        return self._review_with_current_action(review)

    def confirm_action_reviews(
        self,
        recording_id: UUID,
        request: ActionReviewConfirmationRequest,
        *,
        include_todos: bool = True,
    ) -> ActionReviewConfirmationResponse:
        with self._mutation_lock:
            self.prepare()
            draft = self._load_current_draft(recording_id)
            if request.draft_id != draft.draft_id or request.source_version != draft.source_version:
                raise ActionConflictError("Session insights changed; review the latest actions")
            candidates, path = self._confirmation_scope(recording_id, draft, include_todos)
            candidate_ids = [candidate.id for candidate in candidates]
            if not candidate_ids and not request.confirm_empty:
                raise ActionValidationError(
                    "There are no proposed actions to confirm", reason="no_action_candidates"
                )
            action_ids = self._reviewed_action_ids(recording_id, draft, candidates)
            if path.is_file():
                existing = self._load_model(
                    path, ActionReviewConfirmationResponse, "Failed to load Action confirmation"
                )
                if (
                    existing.draft_id == draft.draft_id
                    and existing.source_version == draft.source_version
                    and existing.candidate_ids == candidate_ids
                    and existing.action_ids == action_ids
                ):
                    return existing
            confirmation = ActionReviewConfirmationResponse(
                recording_id=recording_id,
                draft_id=draft.draft_id,
                source_version=draft.source_version,
                candidate_ids=candidate_ids,
                action_ids=action_ids,
                confirmed_at=self.now(),
            )
            self._atomic_write(path, confirmation.model_dump(mode="json"))
            return confirmation

    def load_action_review_confirmation(
        self, recording_id: UUID, *, include_todos: bool = True
    ) -> ActionReviewConfirmationResponse:
        with self._mutation_lock:
            self.prepare()
            draft = self._load_current_draft(recording_id)
            return self._load_confirmation(recording_id, draft, include_todos=include_todos)

    def _load_confirmation(
        self, recording_id: UUID, draft: CompletedSessionInsights, *, include_todos: bool
    ) -> ActionReviewConfirmationResponse:
        candidates, path = self._confirmation_scope(recording_id, draft, include_todos)
        if not path.is_file():
            raise ActionNotFoundError("Action review confirmation was not found")
        confirmation = self._load_model(
            path, ActionReviewConfirmationResponse, "Failed to load Action confirmation"
        )
        candidate_ids = [candidate.id for candidate in candidates]
        if (
            confirmation.draft_id != draft.draft_id
            or confirmation.source_version != draft.source_version
            or confirmation.candidate_ids != candidate_ids
        ):
            raise ActionConflictError("Session insights changed; review the latest actions")
        try:
            action_ids = self._reviewed_action_ids(recording_id, draft, candidates)
        except ActionValidationError as error:
            raise ActionNotFoundError("Action review confirmation is no longer current") from error
        if confirmation.action_ids != action_ids:
            raise ActionNotFoundError("Action review confirmation is no longer current")
        return confirmation

    def load_confirmed_plan(
        self, recording_id: UUID
    ) -> tuple[ActionReviewConfirmationResponse, list[tuple[ActionCandidate, Action]]]:
        with self._mutation_lock:
            draft = self._load_current_draft(recording_id)
            confirmation = self._load_confirmation(recording_id, draft, include_todos=True)
            plan = []
            for candidate in draft.result.action_candidates:
                review = self._load_draft_candidate_review(recording_id, draft, candidate)
                if review is not None and review.action is not None:
                    action = self._load_action_if_present(review.action.id)
                    if action is None:
                        raise ActionNotFoundError("Action review confirmation is no longer current")
                    plan.append((candidate, action))
            return confirmation, plan

    def _confirmation_scope(
        self, recording_id: UUID, draft: CompletedSessionInsights, include_todos: bool
    ) -> tuple[list[ActionCandidate], Path]:
        all_candidates = draft.result.action_candidates
        candidates = (
            all_candidates
            if include_todos
            else [
                candidate
                for candidate in all_candidates
                if not isinstance(candidate, TodoCandidate)
            ]
        )
        suffix = ".legacy" if len(candidates) != len(all_candidates) else ""
        return candidates, self.confirmations_directory / f"{recording_id}{suffix}.json"

    def _reviewed_action_ids(
        self, recording_id: UUID, draft: CompletedSessionInsights, candidates: list[ActionCandidate]
    ) -> list[UUID]:
        action_ids: list[UUID] = []
        for candidate in candidates:
            review = self._load_draft_candidate_review(recording_id, draft, candidate)
            if (
                review is None
                or review.draft_id != draft.draft_id
                or review.source_version != draft.source_version
            ):
                raise ActionValidationError(
                    "Review every proposed action before confirming",
                    reason="unreviewed_action_candidate",
                )
            if review.disposition == "rejected" and review.action is None:
                continue
            action = (
                self._load_action_if_present(review.action.id)
                if review.action is not None
                else None
            )
            if review.disposition not in ("activated", "linked_existing") or (
                action is None or action.state != "active"
            ):
                raise ActionValidationError(
                    "Review every proposed action before confirming",
                    reason="unreviewed_action_candidate",
                )
            action_ids.append(action.id)
        return action_ids

    def list_actions(self, recording_id: UUID | None = None) -> list[Action]:
        self._recover_pending_deletions()
        actions: list[Action] = []
        if not self.actions_directory.is_dir():
            return actions
        try:
            paths = list(self.actions_directory.glob("*.json"))
        except OSError as error:
            raise ActionStorageError("Failed to list Actions") from error
        for path in paths:
            action = self._load_stored_action(path)
            if (recording_id is None or action.recording_id == recording_id) and (
                not isinstance(action, TodoAction) or self._todo_is_approved(action)
            ):
                actions.append(action)
        return sorted(actions, key=lambda item: item.created_at, reverse=True)

    def load_action(self, action_id: UUID) -> Action:
        self._recover_pending_deletions()
        action = self._load_action_if_present(action_id)
        if action is None or (
            isinstance(action, TodoAction) and not self._todo_is_approved(action)
        ):
            raise ActionNotFoundError("Mood Action was not found")
        return action

    def reminder_preferences(self) -> ReminderPreferences:
        path = self.root / "reminder-preferences.json"
        if not path.is_file():
            return ReminderPreferences()
        return self._load_model(path, ReminderPreferences, "Failed to load reminder preferences")

    def set_reminder_category(
        self, category: ReminderCategory, enabled: bool
    ) -> ReminderPreferences:
        with self._mutation_lock:
            preferences = self.reminder_preferences()
            if getattr(preferences, category) == enabled:
                return preferences
            updated = preferences.model_copy(update={category: enabled})
            self._atomic_write(self.root / "reminder-preferences.json", updated.model_dump())
            return updated

    @staticmethod
    def _require_time(required: bool, schedule: ActionSchedule | None) -> None:
        if required and not (schedule and schedule.date and schedule.time):
            raise ActionValidationError(
                "This action needs a date and a time.", reason="missing_required_time"
            )

    @staticmethod
    def _time_required(candidate: ActionCandidate, schedule: ActionSchedule | None) -> bool:
        suggestion = candidate.suggested_schedule
        required = bool(suggestion and suggestion.time_required)
        ActionService._require_time(required, schedule)
        return required

    @staticmethod
    def _validate_action_schedule(
        kind: str,
        schedule: ActionSchedule,
        now: datetime,
        *,
        previous: ActionSchedule | None = None,
        allow_legacy: bool = False,
    ) -> None:
        if schedule.alert == "legacy" and not allow_legacy:
            raise ActionValidationError("Choose a reminder option.", reason="invalid_schedule")
        if kind == "record_mood":
            if schedule.alert not in ("off", "at"):
                raise ActionValidationError(
                    "Mood check-in alerts must be on the scheduled day.", reason="invalid_schedule"
                )
            if (
                schedule.end_date
                and schedule.date
                and (schedule.end_date - schedule.date).days >= 365
            ):
                raise ActionValidationError(
                    "Choose an end date within 365 days of the first check-in.",
                    reason="invalid_schedule",
                )
        if schedule.alert not in ("off", "legacy") and not schedule.repeat:
            window = one_off_alert(schedule)
            if window is None or (
                window.scheduled_at < now
                and (previous is None or one_off_alert(previous) != window)
            ):
                raise ActionConflictError("Choose an upcoming reminder date and time.")

    @staticmethod
    def _mood_schedule_settings(
        settings: RecordMoodActionSettings, schedule: ActionSchedule
    ) -> RecordMoodActionSettings:
        start = schedule.date
        end = (schedule.end_date if schedule.repeat else start) if start else None
        # Legacy consumers still read the check-in date range. The action clock and
        # the fallback used only for alerts remain separate on the reviewed schedule.
        clock = schedule.time or (schedule.date_only_time if schedule.alert == "at" else None)
        if start is None:
            clock = None
        return settings.model_copy(
            update={
                "start_date": start,
                "end_date": end,
                "duration_kind": "fixed" if end else "ongoing" if start else "unscheduled",
                "duration_days": (end - start).days + 1 if end and start else None,
                "preferred_check_in_time": clock,
                "preferred_time_zone": schedule.time_zone if clock else None,
                "cadence": schedule.repeat if clock else None,
                "weekly_weekday": start.weekday()
                if start and clock and schedule.repeat == "weekly"
                else None,
                "schedule_origin": "user_selected",
            }
        )

    @staticmethod
    def _scheduled_todo_reminder(
        action: TodoAction, schedule: ActionSchedule
    ) -> TodoReminder | None:
        window = one_off_alert(schedule)
        if window is None:
            return None
        zone = (
            schedule.custom.time_zone
            if schedule.alert == "custom" and schedule.custom
            else schedule.time_zone
        )
        local = window.scheduled_at.astimezone(ZoneInfo(zone))
        rule = TodoReminderRule(date=local.date(), time=local.strftime("%H:%M"), time_zone=zone)
        current = action.reminder
        if current and (
            ActionService._todo_reminder_rule(current) == rule
            or (action.schedule and one_off_alert(action.schedule) == window)
        ):
            return current.model_copy(update={"state": "enabled"})
        return TodoReminder(**rule.model_dump(), id=uuid4())

    def update_action_schedule(
        self,
        action_id: UUID,
        request: ActionScheduleUpdate,
        *,
        available: bool,
        now: datetime,
    ) -> Action:
        with self._mutation_lock:
            action = self.load_action(action_id)
            schedule = request.schedule
            if schedule == action.schedule:
                return action
            if action.revision != request.expected_revision:
                raise ActionConflictError("The action changed. Reload its schedule before saving.")
            if action.state != "active" or (isinstance(action, TodoAction) and action.completed_at):
                raise ActionConflictError("This action is no longer active.")
            self._require_time(action.time_required, schedule)
            legacy = (
                self.load_recurring_reminder(action_id)
                if isinstance(action, (ActivityAction, PracticeAction))
                else None
            )
            previous = action.schedule
            if previous is None and isinstance(action, TodoAction) and action.reminder:
                rule = action.reminder
                previous = ActionSchedule(
                    date=action.settings.due_date,
                    time_zone=rule.time_zone,
                    alert="custom",
                    custom={"date": rule.date, "time": rule.time, "time_zone": rule.time_zone},
                )
            self._validate_action_schedule(
                action.type,
                schedule,
                now,
                previous=previous,
                allow_legacy=legacy is not None and legacy.rule.state == "enabled",
            )
            if schedule.alert not in ("off", "legacy") and schedule.alert != (
                previous.alert if previous else None
            ):
                if not available:
                    raise ActionConflictError("Reminders are currently unavailable.")
                if not self.action_is_confirmed(action):
                    raise ActionConflictError("Confirm the action before enabling reminders.")
            fields = {"schedule": schedule, "revision": action.revision + 1}
            if isinstance(action, MoodAction):
                if (
                    schedule.alert != "off"
                    and action.settings.configuration.input_kind != "numeric_0_10"
                ):
                    raise ActionConflictError("Reminders are unavailable for this mood scale.")
                fields.update(
                    settings=self._mood_schedule_settings(action.settings, schedule),
                    reminder_schedule_revision=action.revision + 1,
                    reminders_enabled=schedule.alert != "off",
                )
            elif isinstance(action, TodoAction):
                fields.update(
                    settings=action.settings.model_copy(update={"due_date": schedule.date}),
                    reminder=self._scheduled_todo_reminder(action, schedule),
                    completed_at=next(
                        (
                            entry.completed_at
                            for entry in action.occurrence_completions
                            if not schedule.repeat and entry.local_date == schedule.date
                        ),
                        None,
                    ),
                )
            elif legacy and legacy.published and action.schedule_publication is None:
                old = one_off_window(
                    legacy.published.local_date, legacy.rule.time, ZoneInfo(legacy.rule.time_zone)
                )
                if old:
                    fields["schedule_publication"] = legacy.published.model_copy(
                        update={"scheduled_at": old.scheduled_at},
                    )
            updated = action.model_copy(update=fields)
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return updated

    def publish_action_schedule(
        self,
        action: ActivityAction | PracticeAction,
        publication: PublishedRecurringReminder,
    ) -> bool:
        with self._mutation_lock:
            if (
                self.load_recurring_action(action.id) != action
                or not self.reminder_preferences().actions
                or not self.action_is_confirmed(action)
            ):
                return False
            updated = action.model_copy(update={"schedule_publication": publication})
            self._atomic_write(self._action_path(action.id), updated.model_dump(mode="json"))
            return True

    def load_todo(self, action_id: UUID) -> TodoAction:
        action = self.load_action(action_id)
        if not isinstance(action, TodoAction):
            raise ActionNotFoundError("To-do was not found")
        return action

    def action_is_confirmed(self, action: Action) -> bool:
        suffixes = ("",) if isinstance(action, TodoAction) else ("", ".legacy")
        for suffix in suffixes:
            path = self.confirmations_directory / f"{action.recording_id}{suffix}.json"
            if not path.is_file():
                continue
            confirmation = self._load_model(
                path, ActionReviewConfirmationResponse, "Failed to load Action confirmation"
            )
            if (
                confirmation.recording_id == action.recording_id
                and confirmation.source_version == action.transcript_version
                and action.id in confirmation.action_ids
            ):
                return True
        return False

    def load_recurring_action(self, action_id: UUID) -> ActivityAction | PracticeAction:
        action = self.load_action(action_id)
        if not isinstance(action, (ActivityAction, PracticeAction)):
            raise ActionNotFoundError("Activity or practice was not found")
        return action

    def load_recurring_reminder(self, action_id: UUID) -> RecurringReminderRecord | None:
        path = self._recurring_reminder_path(action_id)
        if not path.is_file():
            return None
        return self._load_model(path, RecurringReminderRecord, "Failed to load recurring reminder")

    def update_recurring_reminder(
        self, action_id: UUID, request: RecurringReminderUpdate, *, available: bool
    ) -> RecurringReminderRecord:
        with self._mutation_lock:
            action = self.load_recurring_action(action_id)
            current = self.load_recurring_reminder(action_id)
            if action.schedule and action.schedule.alert not in ("legacy", "off"):
                raise ActionConflictError("Edit this reminder in the action’s Schedule card.")
            same_rule = current is not None and current.rule == request.rule
            switch_to_legacy = (
                action.schedule is not None
                and action.schedule.alert == "off"
                and request.rule.state == "enabled"
            )
            if same_rule and not switch_to_legacy:
                return current
            revision = current.revision if current else 0
            if not same_rule and request.expected_revision != revision:
                raise ActionConflictError("The reminder changed. Reload it before saving.")
            if request.rule.state == "enabled" and (
                (not available and current is None)
                or action.state != "active"
                or not self.action_is_confirmed(action)
            ):
                raise ActionConflictError("An active, confirmed action is required for reminders.")
            if same_rule:
                updated = current
            else:
                updated = RecurringReminderRecord(rule=request.rule, revision=revision + 1)
                if current and current.rule.model_dump(
                    exclude={"state"}
                ) == request.rule.model_dump(exclude={"state"}):
                    updated.published = current.published
                path = self._recurring_reminder_path(action_id)
                self._atomic_write(path, updated.model_dump(mode="json"))
            if switch_to_legacy:
                # The legacy API explicitly schedules an independent recurring alert.
                # Commit the switch after its rule exists. A retry can finish the switch.
                action = action.model_copy(
                    update={
                        "schedule": action.schedule.model_copy(update={"alert": "legacy"}),
                        "revision": action.revision + 1,
                    }
                )
                self._atomic_write(self._action_path(action_id), action.model_dump(mode="json"))
            return updated

    def publish_recurring_reminder(
        self,
        action: ActivityAction | PracticeAction,
        previous: RecurringReminderRecord,
        updated: RecurringReminderRecord,
    ) -> bool:
        with self._mutation_lock:
            if (
                self.load_recurring_action(action.id) != action
                or not self.reminder_preferences().actions
                or not self.action_is_confirmed(action)
                or self.load_recurring_reminder(action.id) != previous
            ):
                return False
            path = self._recurring_reminder_path(action.id)
            self._atomic_write(path, updated.model_dump(mode="json"))
            return True

    def update_todo_reminder(
        self, action_id: UUID, request: TodoReminderUpdate, *, available: bool, now: datetime
    ) -> TodoAction:
        with self._mutation_lock:
            action = self.load_todo(action_id)
            rule = request.rule
            if action.schedule and action.schedule.repeat:
                raise ActionConflictError("Edit this repeating To-do in its Schedule card.")
            current = action.reminder
            if self._todo_reminder_rule(current) == rule:
                return action
            if action.revision != request.expected_revision:
                raise ActionConflictError(
                    "The To-do changed. Reopen it before saving its reminder."
                )
            if action.completed_at:
                raise ActionConflictError("This To-do is complete.")
            if not self.action_is_confirmed(action):
                raise ActionConflictError("Confirm the To-do before scheduling a reminder.")
            same_time = current is not None and (current.date, current.time, current.time_zone) == (
                rule.date,
                rule.time,
                rule.time_zone,
            )
            if rule.state == "enabled":
                if not available and current is None:
                    raise ActionConflictError("Reminders are currently unavailable.")
                self._validate_todo_reminder_time(rule, now)
            if same_time:
                reminder = current.model_copy(update={"state": rule.state})
            else:
                reminder = TodoReminder(**rule.model_dump(), id=uuid4())
            changes = {"reminder": reminder, "revision": action.revision + 1}
            if action.schedule is not None:
                changes["schedule"] = action.schedule.model_copy(
                    update={
                        "alert": "custom" if rule.state == "enabled" else "off",
                        "custom": CustomActionAlert(
                            date=rule.date, time=rule.time, time_zone=rule.time_zone
                        ),
                    }
                )
            updated = action.model_copy(update=changes)
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return updated

    @staticmethod
    def _todo_reminder_rule(reminder: TodoReminder | None) -> TodoReminderRule | None:
        if reminder is None:
            return None
        return TodoReminderRule.model_validate(
            reminder.model_dump(include=set(TodoReminderRule.model_fields))
        )

    @staticmethod
    def _validate_todo_reminder_time(rule: TodoReminderRule, now: datetime) -> None:
        window = one_off_window(rule.date, rule.time, ZoneInfo(rule.time_zone))
        if window is None or window.scheduled_at < now:
            raise ActionConflictError("Choose an upcoming reminder date and time.")

    def publish_todo_reminder(self, action_id: UUID, now: datetime) -> TodoReminder | None:
        with self._mutation_lock:
            action = self.load_todo(action_id)
            rule = action.reminder
            if (
                rule is None
                or rule.state != "enabled"
                or rule.published_at is not None
                or action.completed_at
                or not self.reminder_preferences().actions
                or not self.action_is_confirmed(action)
            ):
                return None
            window = (
                one_off_alert(action.schedule)
                if action.schedule
                else one_off_window(rule.date, rule.time, ZoneInfo(rule.time_zone))
            )
            if window is None or not window.scheduled_at <= now < window.deadline(DELIVERY_WINDOW):
                return None
            published = rule.model_copy(update={"published_at": now})
            updated = action.model_copy(update={"reminder": published})
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return published

    def publish_todo_occurrence(
        self, action_id: UUID, now: datetime
    ) -> PublishedRecurringReminder | None:
        with self._mutation_lock:
            action = self.load_todo(action_id)
            if (
                not action.schedule
                or not action.schedule.repeat
                or action.completed_at
                or not self.reminder_preferences().actions
                or not self.action_is_confirmed(action)
            ):
                return None
            occurrence = alert_occurrence(action.schedule, now)
            if occurrence is None:
                return None
            day, window = occurrence
            if (
                now >= window.deadline(DELIVERY_WINDOW)
                or (action.schedule_publication and action.schedule_publication.local_date == day)
                or any(entry.local_date == day for entry in action.occurrence_completions)
            ):
                return None
            published = PublishedRecurringReminder(
                local_date=day, published_at=now, scheduled_at=window.scheduled_at
            )
            updated = action.model_copy(update={"schedule_publication": published})
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return published

    @staticmethod
    def todo_outcome_zone(action: TodoAction, fallback: str) -> ZoneInfo:
        if action.schedule:
            return ZoneInfo(action.schedule.time_zone)
        if action.reminder:
            return ZoneInfo(action.reminder.time_zone)
        return ZoneInfo(fallback)

    @staticmethod
    def _todo_occurrence_is_open(action: TodoAction, day: date, now: datetime) -> None:
        schedule = action.schedule
        if action.completed_at or not schedule or not schedule.repeat:
            raise ActionConflictError("This To-do is not a repeating action.")
        occurrences = occurrence_schedule(schedule, schedule.time or "00:00")
        if not occurrences or not occurrences.includes(day):
            raise ActionConflictError("This date is not part of the To-do schedule.")
        if day > now.astimezone(occurrences.zone).date():
            # A published early alert can open its own occurrence ahead of local midnight.
            publication = action.schedule_publication
            current = alert_occurrence(schedule, now)
            if (
                not publication
                or publication.local_date != day
                or not current
                or current[0] != day
                or publication.scheduled_at != current[1].scheduled_at
                or now < publication.published_at
            ):
                raise ActionConflictError("This occurrence is not available yet.")

    @staticmethod
    def latest_todo_outcome(action: TodoAction, day: date | None) -> TodoOutcome | None:
        return next(
            (entry for entry in reversed(action.outcomes) if entry.occurrence_date == day), None
        )

    @staticmethod
    def todo_completed_at(action: TodoAction, day: date | None) -> datetime | None:
        if day is None:
            return action.completed_at
        return next(
            (
                entry.completed_at
                for entry in action.occurrence_completions
                if entry.local_date == day
            ),
            None,
        )

    def save_todo_outcome(
        self, action_id: UUID, request: SaveTodoOutcomeRequest, now: datetime
    ) -> tuple[TodoAction, bool]:
        with self._mutation_lock:
            action = self.load_todo(action_id)
            if not self.action_is_confirmed(action):
                raise ActionConflictError("Confirm this To-do before logging an outcome.")
            day = request.occurrence_date
            values = TodoOutcomeValues.model_validate(
                request.model_dump(include=set(TodoOutcomeValues.model_fields))
            )
            latest = self.latest_todo_outcome(action, day)
            if latest and values.model_dump() == latest.model_dump(
                include=set(TodoOutcomeValues.model_fields)
            ):
                return action, False
            if action.revision != request.expected_revision:
                raise ActionConflictError("The To-do changed. Reopen it before logging an outcome.")
            if (latest.id if latest else None) != request.expected_outcome_id:
                raise ActionConflictError("An outcome was just logged. Reopen the To-do to see it.")
            if self.todo_completed_at(action, day):
                raise ActionConflictError("This To-do is already complete.")
            if day is not None:
                self._todo_occurrence_is_open(action, day, now)
            elif action.schedule and action.schedule.repeat:
                raise ActionConflictError("Choose the occurrence date for this repeating To-do.")
            elif (
                values.relevant_date
                > now.astimezone(self.todo_outcome_zone(action, request.time_zone)).date()
            ):
                raise ActionConflictError("Choose today or an earlier date for the outcome.")
            return self._write_todo_outcome(action, values, day, now), True

    def _write_todo_outcome(
        self, action: TodoAction, values: TodoOutcomeValues | None, day: date | None, now: datetime
    ) -> TodoAction:
        fields = {}
        if values is not None:
            entry = TodoOutcome(**values.model_dump(), id=uuid4(), recorded_at=now)
            fields["outcomes"] = [*action.outcomes, entry]
        if values is None or values.outcome == "completed":
            if day is None:
                fields.update(completed_at=now, revision=action.revision + 1)
            else:
                entry = TodoOccurrenceCompletion(local_date=day, completed_at=now)
                fields["occurrence_completions"] = [*action.occurrence_completions, entry]
        updated = action.model_copy(update=fields)
        self._atomic_write(self._action_path(action.id), updated.model_dump(mode="json"))
        return updated

    def _legacy_todo_completion_values(
        self, action: TodoAction, day: date | None, now: datetime
    ) -> TodoOutcomeValues | None:
        if self.latest_todo_outcome(action, day) is None:
            return None
        return TodoOutcomeValues(
            outcome="completed",
            occurrence_date=day,
            relevant_date=day or now.astimezone(self.todo_outcome_zone(action, "UTC")).date(),
        )

    def complete_todo_occurrence(self, action_id: UUID, day: date, now: datetime) -> TodoAction:
        with self._mutation_lock:
            action = self.load_todo(action_id)
            if self.todo_completed_at(action, day):
                return action
            if not self.action_is_confirmed(action):
                raise ActionConflictError("Confirm this To-do before completing it.")
            self._todo_occurrence_is_open(action, day, now)
            return self._write_todo_outcome(
                action, self._legacy_todo_completion_values(action, day, now), day, now
            )

    def complete_todo(self, action_id: UUID) -> TodoAction:
        with self._mutation_lock:
            action = self.load_todo(action_id)
            if action.completed_at is not None:
                return action
            if action.schedule and action.schedule.repeat:
                raise ActionConflictError("Choose the occurrence date for this repeating To-do.")
            now = self.now()
            return self._write_todo_outcome(
                action, self._legacy_todo_completion_values(action, None, now), None, now
            )

    def update_todo_due_date(self, action_id: UUID, request: TodoDueDateRequest) -> TodoAction:
        with self._mutation_lock:
            action = self.load_action(action_id)
            if not isinstance(action, TodoAction):
                raise ActionNotFoundError("To-do was not found")
            if action.settings.due_date == request.due_date:
                return action
            if action.revision != request.expected_revision:
                raise ActionConflictError(
                    "The To-do changed. Reopen it before updating its due date."
                )
            if action.schedule is not None:
                if action.schedule.repeat:
                    raise ActionConflictError("Edit this repeating To-do in its Schedule card.")
                changes = {"date": request.due_date}
                if request.due_date is None and action.schedule.alert in (
                    "at",
                    "before_15",
                    "before_60",
                    "before_day",
                ):
                    changes["alert"] = "off"
                schedule = action.schedule.model_copy(update=changes)
                return self.update_action_schedule(
                    action_id,
                    ActionScheduleUpdate(schedule=schedule, expected_revision=action.revision),
                    available=True,
                    now=self.now(),
                )
            settings = action.settings.model_copy(update={"due_date": request.due_date})
            updated = action.model_copy(
                update={"settings": settings, "revision": action.revision + 1}
            )
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return updated

    def delete_action(self, action_id: UUID) -> tuple[Action, int]:
        with self._mutation_lock:
            return self._delete_action(action_id)

    def _delete_action(self, action_id: UUID) -> tuple[Action, int]:
        self.prepare()
        action = self.load_action(action_id)
        action_path = self._action_path(action_id)
        review_paths = self._review_paths_for_action(action_id)
        confirmation_paths = self._confirmation_paths_for_action(action_id)
        entries_path = self._entry_directory(action_id)
        deletion_path = self._deletion_path(action_id)

        try:
            entry_count = (
                sum(1 for path in entries_path.glob("*.json") if path.is_file())
                if entries_path.is_dir()
                else 0
            )
            deletion_path.mkdir(parents=True, exist_ok=False)
        except OSError as error:
            raise ActionStorageError("Failed to prepare Action deletion") from error

        moves = [
            *[
                (review_path, deletion_path / "reviews" / review_path.name)
                for review_path in review_paths
            ],
            *[(path, deletion_path / "confirmations" / path.name) for path in confirmation_paths],
            (entries_path, deletion_path / "entries" / entries_path.name),
            (
                self.reminders_directory / str(action_id),
                deletion_path / "reminders" / str(action_id),
            ),
            (action_path, deletion_path / "records" / action_path.name),
        ]
        moved: list[tuple[Path, Path]] = []
        try:
            for source, destination in moves:
                if not source.exists():
                    continue
                destination.parent.mkdir(parents=True, exist_ok=True)
                source.replace(destination)
                moved.append((source, destination))
        except OSError as error:
            rollback_error = self._rollback_staged_deletion(moved, deletion_path)
            raise ActionStorageError("Failed to stage Action deletion") from (
                rollback_error or error
            )

        try:
            shutil.rmtree(deletion_path)
        except OSError as error:
            raise ActionStorageError("Failed to finalize Action deletion") from error
        return action, entry_count

    def save_draft(
        self, action_id: UUID, entry_id: UUID, request: SaveMoodEntryDraftRequest
    ) -> MoodEntry:
        with self._mutation_lock:
            return self._save_draft(action_id, entry_id, request)

    def open_daily(
        self,
        action_id: UUID,
        time_zone: str,
        *,
        adaptive: bool = False,
        at: datetime | None = None,
        prepare_only: bool = False,
        initial_answers: dict | None = None,
    ) -> MoodEntry:
        """Reserve the existing entry before preparation or answers, in one process."""
        with self._mutation_lock:
            action = self.load_action(action_id)
            if not isinstance(action, MoodAction):
                raise ActionValidationError(
                    "This Action does not accept mood entries", reason="wrong_action_type"
                )
            if action.state != "active":
                raise ActionConflictError("This Action is not active")
            zone_name = (
                action.schedule.time_zone
                if action.schedule
                else action.settings.preferred_time_zone or time_zone
            )
            now = (at or self.now()).astimezone(ZoneInfo(zone_name))
            today = now.date()
            # A conversational handoff follows the same planned days as the visible to-do.
            # Older/direct entry APIs retain their existing behavior.
            if initial_answers is not None and not mood_occurs_on(action, today):
                raise ActionConflictError("Your mood check-in isn’t open today.")
            matches = [
                entry
                for entry in self.list_entries(action_id)
                if entry.values.relevant_date == today
            ]
            if matches:
                entry = max(
                    matches,
                    key=lambda item: (item.status == "confirmed", item.updated_at, str(item.id)),
                )
                if entry.check_in_time_zone is None:
                    entry = entry.model_copy(update={"check_in_time_zone": zone_name})
                    self._save_entry(entry)
                if entry.prepared_only and not prepare_only:
                    entry = self._start_prepared_entry(entry, now)
                # A handoff may initialize a new/untouched draft, but never replace a
                # person's existing answers or a confirmed check-in.
                if (
                    initial_answers
                    and entry.adaptive
                    and entry.status == "draft"
                    and (
                        entry.values.current_step == "mood"
                        and entry.values.mood_value is None
                        and not entry.values.summary_input()
                        and all(
                            getattr(entry.values, key) is None
                            for key in ("energy_value", "sleep_quality_value", "motivation_value")
                        )
                    )
                ):
                    values = MoodEntryValues.model_validate(
                        {**entry.values.model_dump(), **initial_answers}
                    )
                    return self._save_draft(
                        action_id,
                        entry.id,
                        SaveMoodEntryDraftRequest(values=values, expected_revision=entry.revision),
                    )
                return entry
            values = MoodEntryValues(
                relevant_date=today,
                day_key=today,
                entry_time=now,
                timezone_offset_minutes=int(now.utcoffset().total_seconds() // 60),
                **(initial_answers or {}),
            )
            self._validate_values(action, values, confirmed=False)
            entry = self._next_entry(
                existing=None,
                entry_id=uuid4(),
                action_id=action_id,
                values=values,
                status="draft",
                now=now.astimezone(UTC),
                idempotency_key=None,
            )
            entry = entry.model_copy(
                update={
                    "check_in_time_zone": zone_name,
                    "adaptive": adaptive,
                    "prepared_only": prepare_only,
                }
            )
            self._save_entry(entry)
            return entry

    def load_entry(self, action_id: UUID, entry_id: UUID) -> MoodEntry:
        self.load_action(action_id)
        entry = self._load_entry_if_present(action_id, entry_id)
        if entry is None:
            raise ActionNotFoundError("Mood entry was not found")
        return entry

    def load_mood_action(self, action_id: UUID) -> MoodAction:
        action = self.load_action(action_id)
        if not isinstance(action, MoodAction):
            raise ActionNotFoundError("Record mood action was not found")
        return action

    def reminder_actions(self) -> list[MoodAction]:
        self._recover_pending_deletions()
        actions = []
        for path in self.actions_directory.glob("*.json"):
            try:
                action = self._load_stored_action(path)
            except ActionStorageError as error:
                logger.warning(
                    "event=mood_reminder_action_read_failed error_type=%s", type(error).__name__
                )
                continue
            if isinstance(action, MoodAction):
                actions.append(action)
        return sorted(actions, key=lambda item: item.created_at)

    @staticmethod
    def _schedule_is_editable(action: MoodAction, now: datetime) -> bool:
        zone = ZoneInfo(action.settings.preferred_time_zone or "UTC")
        _, end = schedule_dates(action)
        return action.state == "active" and (end is None or now.astimezone(zone).date() <= end)

    def _validate_reminder_enable(self, action: MoodAction, available: bool, now: datetime) -> None:
        if not available:
            raise ActionConflictError("Reminders are currently unavailable.")
        if (
            not self._schedule_is_editable(action, now)
            or action.settings.configuration.input_kind != "numeric_0_10"
            or reminder_schedule(action) is None
        ):
            raise ActionConflictError(
                "Choose an active schedule for Record mood before enabling reminders"
            )

    def update_mood_schedule(
        self, action_id: UUID, request: MoodScheduleUpdate, *, available: bool, now: datetime
    ) -> MoodAction:
        with self._mutation_lock:
            action = self.load_mood_action(action_id)
            changes = request.model_dump(exclude={"expected_revision", "reminders_enabled"})
            if action.schedule is not None:
                if any(getattr(action.settings, key) != value for key, value in changes.items()):
                    raise ActionConflictError("Edit this schedule in the action’s Schedule card.")
                if request.reminders_enabled is None:
                    return action
                return self.set_mood_reminders(
                    action_id,
                    request.reminders_enabled,
                    request.expected_revision,
                    available=available,
                    now=now,
                )
            if action.settings.duration_kind == "unscheduled":
                changes["duration_kind"] = "ongoing"
            if any(getattr(action.settings, key) != value for key, value in changes.items()):
                changes["schedule_origin"] = "user_selected"
            try:
                settings = RecordMoodActionSettings.model_validate(
                    action.settings.model_dump() | changes
                )
            except ValidationError as error:
                raise ActionValidationError(
                    "Choose a valid check-in schedule", reason="invalid_schedule"
                ) from error
            enabled = (
                action.reminders_enabled
                if request.reminders_enabled is None
                else request.reminders_enabled
            )
            if settings == action.settings and enabled == action.reminders_enabled:
                return action
            if action.revision != request.expected_revision:
                raise ActionConflictError("The action changed. Reload its schedule before saving.")
            if not self._schedule_is_editable(action, now):
                raise ActionConflictError("This action is no longer active.")
            updated = action.model_copy(
                update={
                    "settings": settings,
                    "reminder_schedule_revision": (
                        action.revision + 1
                        if settings != action.settings
                        else action.reminder_schedule_revision
                    ),
                    "reminders_enabled": enabled,
                    "revision": action.revision + 1,
                }
            )
            if enabled and not action.reminders_enabled:
                self._validate_reminder_enable(updated, available, now)
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return updated

    def set_mood_reminders(
        self,
        action_id: UUID,
        enabled: bool,
        expected_revision: int | None = None,
        *,
        available: bool = True,
        now: datetime | None = None,
    ) -> MoodAction:
        with self._mutation_lock:
            action = self.load_mood_action(action_id)
            if action.reminders_enabled == enabled:
                return action
            if expected_revision is not None and action.revision != expected_revision:
                raise ActionConflictError("The action changed. Reload its schedule before saving.")
            if action.schedule is not None:
                try:
                    schedule = ActionSchedule.model_validate(
                        action.schedule.model_dump()
                        | {
                            "alert": "at" if enabled else "off",
                        }
                    )
                except ValidationError as error:
                    raise ActionValidationError(
                        "Choose a date and reminder time before enabling reminders.",
                        reason="invalid_schedule",
                    ) from error
                return self.update_action_schedule(
                    action_id,
                    ActionScheduleUpdate(schedule=schedule, expected_revision=action.revision),
                    available=available,
                    now=now or self.now(),
                )
            if enabled:
                self._validate_reminder_enable(action, available, now or self.now())
            updated = action.model_copy(
                update={"reminders_enabled": enabled, "revision": action.revision + 1}
            )
            self._atomic_write(self._action_path(action_id), updated.model_dump(mode="json"))
            return updated

    def load_mood_reminder(self, action_id: UUID, reminder_id: UUID) -> StoredMoodReminder | None:
        path = self._reminder_path(action_id, reminder_id)
        if not path.is_file():
            return None
        occurrence = self._load_model(
            path, StoredMoodReminderRecord, "Failed to load mood reminder"
        ).root
        identity = occurrence if isinstance(occurrence, MoodReminderOccurrence) else occurrence.card
        if identity is not None and (identity.id != reminder_id or identity.action_id != action_id):
            raise ActionStorageError("Mood reminder identity does not match its storage path")
        return occurrence

    def pending_mood_reminders(self, action_id: UUID) -> list[MoodReminderOccurrence]:
        directory = self.reminders_directory / str(action_id)
        pending = []
        for path in directory.glob("*.json"):
            try:
                reminder_id = UUID(path.stem)
            except ValueError as error:
                raise ActionStorageError("Invalid stored mood reminder identity") from error
            occurrence = self.load_mood_reminder(action_id, reminder_id)
            if isinstance(occurrence, MoodReminderOccurrence) and occurrence.status == "pending":
                pending.append(occurrence)
        return pending

    def mood_day_complete(self, action_id: UUID, day: date) -> bool:
        return any(entry.status == "confirmed" for entry in self.list_entries(action_id, day, day))

    @staticmethod
    def _reminder_action_matches(
        action: MoodAction, occurrence: MoodReminderOccurrence, at: datetime
    ) -> bool:
        schedule = reminder_schedule(action)
        return (
            action.state == "active"
            and action.reminders_enabled
            and action.revision == occurrence.action_revision
            and action.settings.configuration.input_kind == "numeric_0_10"
            and schedule is not None
            and action.settings.preferred_time_zone == occurrence.time_zone
            and at < occurrence.generation_deadline
            and at.astimezone(ZoneInfo(occurrence.time_zone)).date() == occurrence.local_date
            and schedule.includes(occurrence.local_date)
        )

    def save_mood_reminder(
        self,
        previous: StoredMoodReminder | None,
        occurrence: MoodReminderOccurrence,
        *,
        action: MoodAction | None,
        at: datetime,
        preparation: MoodPreparation | None = None,
        previous_preparation: MoodPreparation | None = None,
    ) -> bool:
        """Compare-and-save a claim or outcome without overwriting a newer worker."""
        with self._mutation_lock:
            actual = self._load_action_if_present(occurrence.action_id)
            if not isinstance(actual, MoodAction):
                return False
            if self.load_mood_reminder(actual.id, occurrence.id) != previous:
                return False
            if action is None:
                if occurrence.status != "cancelled":
                    raise ValueError("Only cancellation may ignore the action snapshot")
            elif (
                actual != action
                or not self.reminder_preferences().check_ins
                or not self._reminder_action_matches(actual, occurrence, at)
                or self.mood_day_complete(actual.id, occurrence.local_date)
            ):
                return False
            occurrence = MoodReminderOccurrence.model_validate(occurrence.model_dump())
            if action is not None and occurrence.entry_id is not None:
                entry = self._load_entry_if_present(actual.id, occurrence.entry_id)
                if (
                    entry is None
                    or entry.status != "draft"
                    or not entry.adaptive
                    or entry.values.relevant_date != occurrence.local_date
                ):
                    return False
                if occurrence.status == "ready":
                    # A manual open racing a reschedule consumes the existing card.
                    if previous and previous.card and not entry.prepared_only:
                        return False
                    current = entry.ai_preparation
                    if preparation is not None:
                        if (
                            not current
                            or current.status != "pending"
                            or current.generation_id != preparation.generation_id
                            or not isinstance(previous, MoodReminderOccurrence)
                            or previous.preparation_generation_id != preparation.generation_id
                            or preparation.status != "ready"
                            or not preparation.opening
                        ):
                            return False
                        entry = entry.model_copy(update={"ai_preparation": preparation})
                        self._save_entry(entry)
                    elif not current or current.status != "ready" or not current.opening:
                        return False
            if (
                occurrence.status not in ("pending", "ready")
                and isinstance(previous, MoodReminderOccurrence)
                and previous.entry_id
                and previous.preparation_generation_id
            ):
                self.release_preparation(
                    actual.id,
                    previous.entry_id,
                    previous.preparation_generation_id,
                    previous_preparation,
                )
            if previous != occurrence:
                self._atomic_write(
                    self._reminder_path(actual.id, occurrence.id),
                    occurrence.model_dump(mode="json"),
                )
            return True

    def reserve_mood_reminder_entry(
        self, action: MoodAction, occurrence: MoodReminderOccurrence, at: datetime
    ) -> tuple[MoodReminderOccurrence, MoodEntry] | None:
        with self._mutation_lock:
            if (
                self._load_action_if_present(action.id) != action
                or not self._reminder_action_matches(action, occurrence, at)
                or self.load_mood_reminder(action.id, occurrence.id) != occurrence
            ):
                return None
            if occurrence.entry_id is not None:
                entry = self._load_entry_if_present(action.id, occurrence.entry_id)
                if entry is None:
                    return None
            else:
                entry = self.open_daily(
                    action.id, occurrence.time_zone, adaptive=True, at=at, prepare_only=True
                )
            updated = occurrence.model_copy(update={"entry_id": entry.id})
            if not self.save_mood_reminder(occurrence, updated, action=action, at=at):
                return None
            return updated, entry

    def mood_entry_day_complete(self, entry: MoodEntry) -> bool:
        return self.mood_day_complete(entry.action_id, entry.values.relevant_date)

    def open_prepared_entry(
        self, action: MoodAction, entry_id: UUID, at: datetime, *, expected_day: date | None = None
    ) -> MoodEntry:
        with self._mutation_lock:
            if self.load_action(action.id) != action or not self.reminder_preferences().check_ins:
                raise ActionConflictError("This reminder is no longer active")
            entry = self.load_entry(action.id, entry_id)
            if (
                entry.status != "draft"
                or (
                    expected_day is not None
                    and (
                        entry.values.relevant_date != expected_day
                        or not entry.ai_preparation
                        or entry.ai_preparation.status != "ready"
                        or not entry.ai_preparation.opening
                    )
                )
                or self.mood_entry_day_complete(entry)
            ):
                raise ActionConflictError("This check-in is complete")
            return self._start_prepared_entry(entry, at) if entry.prepared_only else entry

    def _start_prepared_entry(self, entry: MoodEntry, at: datetime) -> MoodEntry:
        values = entry.values.model_copy(
            update={
                "entry_time": at,
                "timezone_offset_minutes": int(at.utcoffset().total_seconds() // 60),
            }
        )
        opened = entry.model_copy(
            update={
                "prepared_only": False,
                "values": values,
                "updated_at": at.astimezone(UTC),
                "check_in_time_zone": str(at.tzinfo),
            }
        )
        self._save_entry(opened)
        return opened

    def claim_preparation(
        self,
        action_id: UUID,
        entry_id: UUID,
        model: str,
        *,
        retry: bool = False,
        generation_id: UUID | None = None,
        at: datetime | None = None,
    ) -> tuple[MoodEntry, bool]:
        with self._mutation_lock:
            entry = self.load_entry(action_id, entry_id)
            preparation = entry.ai_preparation
            now = at or self.now()
            extend_questions = (
                preparation is not None
                and preparation.status == "ready"
                and preparation.prompt_version == "v1"
                and entry.status == "draft"
            )
            if preparation is not None:
                retry_failure = retry and preparation.status == "unavailable"
                if preparation.status != "pending" and not extend_questions and not retry_failure:
                    return entry, False
                if preparation.status == "pending" and now - preparation.started_at < timedelta(
                    seconds=90
                ):
                    return entry, False
            if entry.status == "confirmed":
                return entry, False
            action = self.load_action(action_id)
            if action.state != "active":
                raise ActionConflictError("This Action is not active")
            preparation = MoodPreparation(
                status="pending",
                generation_id=generation_id or uuid4(),
                started_at=now,
                model=model,
                prompt_version="v5" if entry.adaptive else "v2",
                opening=preparation.opening if preparation is not None else None,
                support=preparation.support if preparation is not None else None,
                sources=preparation.sources if preparation is not None else [],
                generated_at=preparation.generated_at if preparation is not None else None,
                last_failure_reason=(preparation.failure_reason or preparation.last_failure_reason)
                if preparation is not None
                else None,
                last_validation_reason=preparation.last_validation_reason
                if preparation is not None
                else None,
                provider_attempts=preparation.provider_attempts if preparation is not None else 0,
            )
            entry = entry.model_copy(update={"ai_preparation": preparation})
            self._save_entry(entry)
            return entry, True

    def finish_preparation(
        self, action_id: UUID, entry_id: UUID, preparation: MoodPreparation
    ) -> MoodEntry:
        with self._mutation_lock:
            entry = self.load_entry(action_id, entry_id)
            action = self.load_action(action_id)
            current = entry.ai_preparation
            if (
                current is None
                or current.status != "pending"
                or current.generation_id != preparation.generation_id
            ):
                return entry
            if action.state != "active":
                preparation = preparation.model_copy(
                    update={
                        "status": "ready" if current.opening is not None else "unavailable",
                        "opening": current.opening,
                        "support": current.support,
                        "sources": current.sources,
                        "generated_at": current.generated_at,
                    }
                )
            # Metadata never advances the answer revision or replaces newer answers.
            entry = entry.model_copy(update={"ai_preparation": preparation})
            self._save_entry(entry)
            return entry

    def release_preparation(
        self,
        action_id: UUID,
        entry_id: UUID,
        generation_id: UUID,
        previous: MoodPreparation | None,
    ) -> None:
        with self._mutation_lock:
            try:
                entry = self.load_entry(action_id, entry_id)
            except ActionNotFoundError:
                return
            current = entry.ai_preparation
            if current and current.status == "pending" and current.generation_id == generation_id:
                # A reclaimed lease cannot be restored as another in-flight request.
                if previous and previous.status == "pending":
                    previous = None
                if previous is None and current.opening is not None:
                    previous = current.model_copy(
                        update={"status": "ready", "failure_reason": None}
                    )
                self._save_entry(entry.model_copy(update={"ai_preparation": previous}))

    def claim_reflection(
        self, action_id: UUID, entry_id: UUID, model: str, expected_revision: int, *, retry: bool
    ) -> tuple[MoodEntry, bool]:
        with self._mutation_lock:
            entry = self.load_entry(action_id, entry_id)
            if entry.status == "confirmed":
                return entry, False
            self._ensure_revision(entry, expected_revision)
            if (
                not entry.adaptive
                or entry.values.current_step != "reflection"
                or (entry.values.mood_value is None and not entry.values.mood_label)
            ):
                raise ActionConflictError("Save your ratings before starting a reflection")
            if self.load_action(action_id).state != "active":
                raise ActionConflictError("This Action is not active")
            now = self.now()
            current = entry.ai_reflection
            if current is not None:
                if current.status == "ready" or (current.status == "unavailable" and not retry):
                    return entry, False
                if current.status == "pending" and now - current.started_at < timedelta(seconds=40):
                    return entry, False
            entry = entry.model_copy(
                update={
                    "ai_reflection": MoodReflection(
                        status="pending",
                        generation_id=uuid4(),
                        started_at=now,
                        model=model,
                    )
                }
            )
            self._save_entry(entry)
            return entry, True

    def finish_reflection(
        self, action_id: UUID, entry_id: UUID, reflection: MoodReflection
    ) -> MoodEntry:
        with self._mutation_lock:
            entry = self.load_entry(action_id, entry_id)
            current = entry.ai_reflection
            if (
                entry.status == "confirmed"
                or current is None
                or current.status != "pending"
                or current.generation_id != reflection.generation_id
            ):
                return entry
            entry = entry.model_copy(update={"ai_reflection": reflection})
            self._save_entry(entry)
            return entry

    def claim_summary(
        self, action_id: UUID, entry_id: UUID, expected_revision: int, *, retry: bool
    ) -> tuple[MoodEntry, bool]:
        with self._mutation_lock:
            entry = self.load_entry(action_id, entry_id)
            self._ensure_revision(entry, expected_revision)
            if entry.status == "draft" and entry.values.current_step != "review":
                raise ActionConflictError("Open the check-in review before generating its summary")
            if not entry.values.summary_input():
                return entry, False
            current = entry.ai_summary
            now = self.now()
            if current is not None and (
                current.status == "ready"
                or (current.status == "unavailable" and not retry)
                or (
                    current.status == "pending" and now - current.started_at < timedelta(seconds=40)
                )
            ):
                return entry, False
            summary = MoodSummary(status="pending", generation_id=uuid4(), started_at=now)
            entry = entry.model_copy(update={"ai_summary": summary})
            self._save_entry(entry)
            return entry, True

    def finish_summary(self, action_id: UUID, entry_id: UUID, summary: MoodSummary) -> MoodEntry:
        with self._mutation_lock:
            entry = self.load_entry(action_id, entry_id)
            current = entry.ai_summary
            if (
                current is None
                or current.status != "pending"
                or current.generation_id != summary.generation_id
            ):
                return entry
            entry = entry.model_copy(update={"ai_summary": summary})
            self._save_entry(entry)
            return entry

    def _save_draft(
        self,
        action_id: UUID,
        entry_id: UUID,
        request: SaveMoodEntryDraftRequest,
    ) -> MoodEntry:
        action = self.load_action(action_id)
        self._validate_values(action, request.values, confirmed=False)
        existing = self._load_entry_if_present(action_id, entry_id)
        if existing is not None and existing.status == "confirmed":
            raise ActionConflictError("Confirmed entries must be amended")
        self._ensure_revision(existing, request.expected_revision)
        self._validate_reflection_values(existing, request.values)
        if existing is not None and existing.values == request.values:
            return existing

        now = self.now()
        entry = self._next_entry(
            existing=existing,
            entry_id=entry_id,
            action_id=action_id,
            values=request.values,
            status="draft",
            now=now,
            idempotency_key=None,
        )
        self._save_entry(entry)
        return entry

    def confirm_entry(
        self, action_id: UUID, entry_id: UUID, request: ConfirmMoodEntryRequest
    ) -> MoodEntry:
        with self._mutation_lock:
            return self._confirm_entry(action_id, entry_id, request)

    def _confirm_entry(
        self,
        action_id: UUID,
        entry_id: UUID,
        request: ConfirmMoodEntryRequest,
    ) -> MoodEntry:
        action = self.load_action(action_id)
        self._validate_values(action, request.values, confirmed=True)
        existing = self._load_entry_if_present(action_id, entry_id)
        if existing is not None and existing.status == "confirmed":
            if (
                existing.idempotency_key == request.idempotency_key
                and existing.values == request.values
            ):
                return existing
            raise ActionConflictError("Mood entry is already confirmed")
        self._ensure_revision(existing, request.expected_revision)
        self._validate_reflection_values(existing, request.values)

        now = self.now()
        entry = self._next_entry(
            existing=existing,
            entry_id=entry_id,
            action_id=action_id,
            values=request.values,
            status="confirmed",
            now=now,
            idempotency_key=request.idempotency_key,
        )
        self._save_entry(entry)
        return entry

    def amend_entry(
        self, action_id: UUID, entry_id: UUID, request: AmendMoodEntryRequest
    ) -> MoodEntry:
        with self._mutation_lock:
            return self._amend_entry(action_id, entry_id, request)

    def _amend_entry(
        self,
        action_id: UUID,
        entry_id: UUID,
        request: AmendMoodEntryRequest,
    ) -> MoodEntry:
        action = self.load_action(action_id)
        self._validate_values(action, request.values, confirmed=True)
        existing = self._load_entry_if_present(action_id, entry_id)
        if existing is None:
            raise ActionNotFoundError("Mood entry was not found")
        if existing.status != "confirmed":
            raise ActionConflictError("Draft entries must be saved or confirmed")
        self._ensure_revision(existing, request.expected_revision)
        self._validate_reflection_values(existing, request.values)
        if existing.values == request.values:
            return existing

        entry = self._next_entry(
            existing=existing,
            entry_id=entry_id,
            action_id=action_id,
            values=request.values,
            status="confirmed",
            now=self.now(),
            idempotency_key=existing.idempotency_key,
        )
        self._save_entry(entry)
        return entry

    def list_entries(
        self,
        action_id: UUID,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[MoodEntry]:
        if not isinstance(self.load_action(action_id), MoodAction):
            raise ActionValidationError(
                "This Action does not accept mood entries", reason="wrong_action_type"
            )
        directory = self._entry_directory(action_id)
        if not directory.is_dir():
            return []
        entries = [
            self._load_model(path, MoodEntry, "Failed to load mood entry")
            for path in directory.glob("*.json")
        ]
        return sorted(
            [
                entry
                for entry in entries
                if (date_from is None or entry.values.relevant_date >= date_from)
                and (date_to is None or entry.values.relevant_date <= date_to)
            ],
            key=lambda item: (item.values.relevant_date, item.values.entry_time),
            reverse=True,
        )

    def delete_entry(self, action_id: UUID, entry_id: UUID) -> None:
        with self._mutation_lock:
            self._delete_entry(action_id, entry_id)

    def _delete_entry(self, action_id: UUID, entry_id: UUID) -> None:
        if not isinstance(self.load_action(action_id), MoodAction):
            raise ActionValidationError(
                "This Action does not accept mood entries", reason="wrong_action_type"
            )
        path = self._entry_path(action_id, entry_id)
        entry = self._load_entry_if_present(action_id, entry_id)
        if entry is None:
            raise ActionNotFoundError("Mood entry was not found")
        reminder_id = mood_reminder_id(action_id, entry.values.relevant_date)
        occurrence = self.load_mood_reminder(action_id, reminder_id)
        if (
            isinstance(occurrence, MoodReminderOccurrence)
            and occurrence.entry_id == entry_id
            and occurrence.status in ("pending", "ready")
        ):
            cancelled = occurrence.model_copy(
                update={
                    "status": "cancelled",
                    "reason": "entry_deleted",
                    "finished_at": self.now(),
                    "card": None,
                    "claim_id": None,
                    "claimed_at": None,
                    "preparation_generation_id": None,
                }
            )
            self._atomic_write(
                self._reminder_path(action_id, reminder_id), cancelled.model_dump(mode="json")
            )
        elif (
            isinstance(occurrence, LegacyMoodReminderOccurrence)
            and occurrence.card
            and occurrence.card.entry_id == entry_id
        ):
            self._atomic_write(
                self._reminder_path(action_id, reminder_id),
                LegacyMoodReminderOccurrence().model_dump(),
            )
        try:
            path.unlink()
        except OSError as error:
            raise ActionStorageError("Failed to delete mood entry") from error

    def export_entries(self, action_id: UUID, entry_ids: list[UUID]) -> list[MoodEntry]:
        if len(entry_ids) != len(set(entry_ids)):
            raise ActionValidationError(
                "Export entry IDs are duplicated",
                reason="duplicate_export_entries",
            )
        entries_by_id = {
            entry.id: entry for entry in self.list_entries(action_id) if entry.status == "confirmed"
        }
        if not set(entry_ids) <= set(entries_by_id):
            raise ActionValidationError(
                "Export contains missing or unconfirmed entries",
                reason="invalid_export_entries",
            )
        return [entries_by_id[entry_id] for entry_id in entry_ids]

    @staticmethod
    def _validate_reviewed_settings(
        candidate: RecordMoodCandidate,
        settings: RecordMoodActionSettings,
    ) -> None:
        if candidate.state != "review_ready":
            raise ActionValidationError(
                "Record mood candidate is not ready for review",
                reason="candidate_not_reviewable",
            )
        if (
            candidate.exact_task != settings.exact_task
            or candidate.frequency != settings.frequency
            or candidate.timing != settings.timing
            or candidate.reference_period != settings.reference_period
            or candidate.configuration != settings.configuration
        ):
            raise ActionValidationError(
                "Only measurements and schedule can be changed before activation",
                reason="clinical_settings_changed",
            )

    @staticmethod
    def _validate_values(
        action: MoodAction | ActivityAction | PracticeAction,
        values: MoodEntryValues,
        *,
        confirmed: bool,
    ) -> None:
        if not isinstance(action, MoodAction):
            raise ActionValidationError(
                "This Action does not accept mood entries", reason="wrong_action_type"
            )
        configuration = action.settings.configuration
        if action.settings.start_date and values.relevant_date < action.settings.start_date:
            raise ActionValidationError(
                "Mood entry is before this Action starts",
                reason="entry_before_action",
            )
        if action.settings.end_date and values.relevant_date > action.settings.end_date:
            raise ActionValidationError(
                "Mood entry is after this Action ends",
                reason="entry_after_action",
            )
        for measurement in ("energy", "sleep_quality", "motivation"):
            if (
                getattr(values, f"{measurement}_value") is not None
                and measurement not in action.settings.what_to_record
            ):
                raise ActionValidationError(
                    "Measurement is not enabled for this Action",
                    reason="unsupported_measurement",
                )
        if configuration.input_kind == "numeric_0_10":
            if values.mood_label is not None:
                raise ActionValidationError(
                    "This Action accepts a numeric mood rating",
                    reason="unsupported_mood_label",
                )
            if values.mood_value is not None and (
                configuration.scale is None or values.scale_id != configuration.scale.id
            ):
                raise ActionValidationError(
                    "Mood rating scale does not match the Action",
                    reason="scale_mismatch",
                )
        else:
            if values.mood_value is not None or values.scale_id is not None:
                raise ActionValidationError(
                    "This Action accepts a mood label",
                    reason="unsupported_mood_rating",
                )
        if confirmed and not any(
            value is not None
            for value in (
                values.mood_value,
                values.mood_label,
                values.context,
                values.thoughts,
                values.actions_taken,
                values.energy_value,
                values.sleep_quality_value,
                values.motivation_value,
                values.custom_feeling,
                values.feelings or None,
            )
        ):
            raise ActionValidationError(
                "Confirmed mood entry cannot be empty",
                reason="empty_confirmed_entry",
            )

    @staticmethod
    def _ensure_revision(existing: MoodEntry | None, expected_revision: int | None) -> None:
        if existing is None:
            if expected_revision is not None:
                raise ActionConflictError("Mood entry no longer matches the reviewed revision")
            return
        if expected_revision is not None and expected_revision != existing.revision:
            raise ActionConflictError("Mood entry changed; review the latest version")

    @staticmethod
    def _validate_reflection_values(existing: MoodEntry | None, values: MoodEntryValues) -> None:
        if existing is None or not existing.adaptive:
            if (
                values.reflection_answers
                or values.reflection_draft
                or values.session_note
                or values.session_note_draft
                or values.current_step == "reflection"
            ):
                raise ActionConflictError("This entry does not use adaptive reflection")
            return
        previous = existing.values.reflection_answers
        if (
            values.reflection_answers[: len(previous)] != previous
            or len(values.reflection_answers) > len(previous) + 1
        ):
            raise ActionConflictError("Reflection answers changed; reopen your check-in")
        if len(values.reflection_answers) == len(previous):
            return
        answer = values.reflection_answers[-1]
        reflection = existing.ai_reflection
        if answer.question_id is not None and (
            reflection is None
            or reflection.generation_id != answer.question_id
            or reflection.reply is None
            or reflection.reply.kind != "question"
            or reflection.reply.text != answer.question
        ):
            raise ActionConflictError("This reflection question changed; reopen your check-in")

    @staticmethod
    def _next_entry(
        *,
        existing: MoodEntry | None,
        entry_id: UUID,
        action_id: UUID,
        values: MoodEntryValues,
        status: str,
        now: datetime,
        idempotency_key: str | None,
    ) -> MoodEntry:
        history = list(existing.revision_history) if existing is not None else []
        reflection = existing.ai_reflection if existing is not None else None
        if existing is not None and existing.values.reflection_input() != values.reflection_input():
            reflection = None
        if reflection is not None and status == "confirmed" and reflection.status != "ready":
            reflection = None
        if existing is not None:
            history.append(
                MoodEntryRevision(
                    revision=existing.revision,
                    values=existing.values,
                    status=existing.status,
                    changed_at=existing.updated_at,
                )
            )
        preparation = existing.ai_preparation if existing is not None else None
        if (
            existing is not None
            and existing.adaptive
            and existing.status == "draft"
            and existing.values.relevant_date != values.relevant_date
        ):
            preparation = None
        summary = existing.ai_summary if existing is not None else None
        if summary is not None and existing.values.summary_input() != values.summary_input():
            summary = None
        return MoodEntry(
            id=entry_id,
            action_id=action_id,
            status=status,
            values=values,
            revision=1 if existing is None else existing.revision + 1,
            revision_history=history,
            idempotency_key=idempotency_key,
            ai_preparation=preparation,
            check_in_time_zone=existing.check_in_time_zone if existing is not None else None,
            adaptive=existing.adaptive if existing is not None else False,
            ai_reflection=reflection,
            ai_summary=summary,
            created_at=now if existing is None else existing.created_at,
            updated_at=now,
            confirmed_at=(
                (existing.confirmed_at if existing is not None else None) or now
                if status == "confirmed"
                else None
            ),
        )

    def _load_current_draft(self, recording_id: UUID) -> CompletedSessionInsights:
        try:
            draft = self.insights_service.load_completed(recording_id)
        except Exception as error:
            raise ActionStorageError("Failed to load session insights") from error
        if draft is None:
            raise ActionNotFoundError("Generate session insights before reviewing Actions")
        collapsed, duplicate_count = SessionInsightsService._collapse_activity_candidates(
            draft.result
        )
        if duplicate_count == 0:
            return draft
        confirmation_path = self.confirmations_directory / f"{recording_id}.json"
        if confirmation_path.is_file():
            confirmation = self._load_model(
                confirmation_path,
                ActionReviewConfirmationResponse,
                "Failed to load Action confirmation",
            )
            if (
                confirmation.draft_id == draft.draft_id
                and confirmation.source_version == draft.source_version
                and confirmation.candidate_ids
                == [candidate.id for candidate in draft.result.action_candidates]
            ):
                return draft
        return replace(draft, result=collapsed)

    def _load_action_if_present(self, action_id: UUID) -> Action | None:
        path = self._action_path(action_id)
        if not path.is_file():
            return None
        return self._load_stored_action(path)

    @staticmethod
    def _load_stored_action(path: Path) -> Action:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            model = {
                "do_enjoyable_or_meaningful_activity": ActivityAction,
                "practise_relaxation_breathing": PracticeAction,
                "todo": TodoAction,
            }.get(payload.get("type"), MoodAction)
            return model.model_validate(payload)
        except Exception as error:
            raise ActionStorageError("Failed to load Action") from error

    def _load_review(
        self, recording_id: UUID, candidate_id: str
    ) -> MoodCandidateReviewResponse | None:
        path = self._review_path(recording_id, candidate_id)
        if not path.is_file():
            return None
        return self._load_model(path, MoodCandidateReviewResponse, "Failed to load Action review")

    @staticmethod
    def _todo_action_id(recording_id: UUID, source_version: str, candidate: TodoCandidate) -> UUID:
        task = SessionInsightsService._normalize_excerpt(
            candidate.extracted_task or candidate.exact_task
        )
        return uuid5(NAMESPACE_URL, f"moodi:todo:{recording_id}:{source_version}:{task}")

    def _candidate_review_key(
        self, recording_id: UUID, source_version: str, candidate: ActionCandidate
    ) -> str:
        if isinstance(candidate, TodoCandidate):
            return str(self._todo_action_id(recording_id, source_version, candidate))
        return candidate.id

    def _load_draft_candidate_review(
        self, recording_id: UUID, draft: CompletedSessionInsights, candidate: ActionCandidate
    ) -> MoodCandidateReviewResponse | None:
        key = self._candidate_review_key(recording_id, draft.source_version, candidate)
        review = self._load_review(recording_id, key)
        if review is not None and isinstance(candidate, TodoCandidate):
            # The commitment and transcript identify the decision across draft-local C numbers.
            return review.model_copy(
                update={"draft_id": draft.draft_id, "candidate_id": candidate.id}
            )
        return review

    def _todo_is_approved(self, action: TodoAction) -> bool:
        review = self._load_review(action.recording_id, str(action.id))
        return (
            review is not None
            and isinstance(review.action, TodoAction)
            and review.action.id == action.id
        )

    def _load_entry_if_present(self, action_id: UUID, entry_id: UUID) -> MoodEntry | None:
        path = self._entry_path(action_id, entry_id)
        if not path.is_file():
            return None
        return self._load_model(path, MoodEntry, "Failed to load mood entry")

    def _find_active_ongoing_action(self) -> MoodAction | None:
        active = (
            action
            for action in self.list_actions()
            if action.type == "record_mood"
            and action.state == "active"
            and action.settings.duration_kind in ("ongoing", "unscheduled")
        )
        return min(active, key=lambda action: (action.created_at, str(action.id)), default=None)

    @staticmethod
    def _candidate_matches_action(
        candidate: RecordMoodCandidate,
        action: MoodAction,
    ) -> bool:
        if not candidate.source_ids:
            return True
        candidate_configuration = candidate.configuration
        action_configuration = action.settings.configuration
        if candidate_configuration is None:
            return False
        candidate_scale = candidate_configuration.scale
        action_scale = action_configuration.scale
        return (
            candidate_configuration.input_kind == action_configuration.input_kind
            and candidate_scale == action_scale
        )

    def _review_with_current_action(
        self, review: MoodCandidateReviewResponse
    ) -> MoodCandidateReviewResponse:
        if review.action is None:
            return review
        current = self._load_action_if_present(review.action.id)
        return review.model_copy(update={"action": current}) if current is not None else review

    def _review_paths_for_action(self, action_id: UUID) -> list[Path]:
        if not self.reviews_directory.is_dir():
            return []
        try:
            paths = list(self.reviews_directory.glob("*.json"))
        except OSError as error:
            raise ActionStorageError("Failed to list Action reviews") from error
        linked: list[Path] = []
        for path in paths:
            review = self._load_model(
                path,
                MoodCandidateReviewResponse,
                "Failed to load Action review",
            )
            if review.action is not None and review.action.id == action_id:
                linked.append(path)
        return linked

    def _confirmation_paths_for_action(self, action_id: UUID) -> list[Path]:
        if not self.confirmations_directory.is_dir():
            return []
        try:
            paths = list(self.confirmations_directory.glob("*.json"))
        except OSError as error:
            raise ActionStorageError("Failed to list Action confirmations") from error
        return [
            path
            for path in paths
            if action_id
            in self._load_model(
                path, ActionReviewConfirmationResponse, "Failed to load Action confirmation"
            ).action_ids
        ]

    @staticmethod
    def _load_model(path: Path, model: type, message: str):
        try:
            return model.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception as error:
            raise ActionStorageError(message) from error

    def _save_entry(self, entry: MoodEntry) -> None:
        if entry.status == "confirmed":
            # Safety replies belong to the live check-in. Keep the person's entry and
            # ordinary summaries, but never store generated crisis metadata in history.
            preparation, reflection, summary = (
                entry.ai_preparation,
                entry.ai_reflection,
                entry.ai_summary,
            )
            if preparation and (
                preparation.support
                or legacy_crisis_kind(
                    preparation.opening.introduction if preparation.opening else None
                )
            ):
                preparation = None
            if reflection and (
                reflection.support
                or legacy_crisis_kind(reflection.reply.text if reflection.reply else None)
            ):
                reflection = None
            if summary and (summary.support or legacy_crisis_kind(summary.text)):
                summary = summary.model_copy(
                    update={"status": "unavailable", "support": None, "text": None}
                )
            entry = entry.model_copy(
                update={
                    "ai_preparation": preparation,
                    "ai_reflection": reflection,
                    "ai_summary": summary,
                }
            )
        directory = self._entry_directory(entry.action_id)
        directory.mkdir(parents=True, exist_ok=True)
        self._atomic_write(
            self._entry_path(entry.action_id, entry.id),
            entry.model_dump(mode="json"),
        )

    def _action_path(self, action_id: UUID) -> Path:
        return self.actions_directory / f"{action_id}.json"

    def _review_path(self, recording_id: UUID, candidate_id: str) -> Path:
        return self.reviews_directory / f"{recording_id}.{candidate_id}.json"

    def _entry_directory(self, action_id: UUID) -> Path:
        return self.entries_directory / str(action_id)

    def _entry_path(self, action_id: UUID, entry_id: UUID) -> Path:
        return self._entry_directory(action_id) / f"{entry_id}.json"

    def _reminder_path(self, action_id: UUID, reminder_id: UUID) -> Path:
        return self.reminders_directory / str(action_id) / f"{reminder_id}.json"

    def _recurring_reminder_path(self, action_id: UUID) -> Path:
        return self.reminders_directory / str(action_id) / "recurring.json"

    def _deletion_path(self, action_id: UUID) -> Path:
        return self.deletions_directory / str(action_id)

    def _recover_pending_deletions(self) -> None:
        with self._mutation_lock:
            self._recover_staged_deletions()

    def _recover_staged_deletions(self) -> None:
        if not self.deletions_directory.is_dir():
            return
        try:
            paths = list(self.deletions_directory.iterdir())
        except OSError as error:
            raise ActionStorageError("Failed to inspect pending Action deletions") from error
        for path in paths:
            if not path.is_dir():
                continue
            try:
                action_id = UUID(path.name)
            except ValueError:
                continue
            if self._action_path(action_id).is_file():
                self._restore_staged_deletion(path)
            else:
                try:
                    shutil.rmtree(path)
                except OSError as error:
                    raise ActionStorageError("Failed to finalize Action deletion") from error

    def _restore_staged_deletion(self, deletion_path: Path) -> None:
        destinations = {
            "records": self.actions_directory,
            "reviews": self.reviews_directory,
            "confirmations": self.confirmations_directory,
            "entries": self.entries_directory,
            "reminders": self.reminders_directory,
        }
        try:
            for group, destination_directory in destinations.items():
                staged_directory = deletion_path / group
                if not staged_directory.is_dir():
                    continue
                for staged in staged_directory.iterdir():
                    destination = destination_directory / staged.name
                    if destination.exists():
                        raise OSError(f"Cannot restore staged Action data: {destination}")
                    staged.replace(destination)
            shutil.rmtree(deletion_path)
        except OSError as error:
            raise ActionStorageError("Failed to recover Action deletion") from error

    @staticmethod
    def _rollback_staged_deletion(
        moved: list[tuple[Path, Path]], deletion_path: Path
    ) -> OSError | None:
        rollback_error: OSError | None = None
        for source, staged in reversed(moved):
            try:
                if staged.exists():
                    staged.replace(source)
            except OSError as error:
                rollback_error = rollback_error or error
        if rollback_error is None:
            try:
                shutil.rmtree(deletion_path)
            except OSError as error:
                rollback_error = error
        return rollback_error

    @staticmethod
    def _atomic_write(destination: Path, payload: dict[str, object]) -> None:
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.tmp")
        try:
            # Each action service serializes writes. A leftover temporary file from
            # a stopped process must not prevent the next committed write.
            temporary.unlink(missing_ok=True)
            with temporary.open("x", encoding="utf-8") as output:
                json.dump(payload, output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(destination)
        except Exception as error:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise ActionStorageError("Failed to save Action data") from error
