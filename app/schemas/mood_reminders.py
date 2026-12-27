from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field, RootModel, model_validator

from app.schemas.actions import MoodAction
from app.schemas.mood_preparation import MoodOpening, MoodReason
from app.schemas.reminders import reminder_id_for_day as mood_reminder_id
from app.schemas.session_insights import StrictModel

MAX_REMINDER_ATTEMPTS = 2
type MoodReminderStatus = Literal["pending", "ready", "skipped", "failed", "cancelled"]
type MoodReminderReason = Literal[
    "luna_skip",
    "legacy_unknown",
    "not_configured",
    "timeout",
    "provider_error",
    "invalid_response",
    "context_error",
    "attempts_exhausted",
    "schedule_changed",
    "window_ended",
    "entry_changed",
    "completed",
    "entry_deleted",
]


class MoodReminderDecision(StrictModel):
    decision: Literal["send", "skip"]
    card_text: str | None = Field(max_length=160)
    source_ids: list[str] = Field(max_length=3)
    # Named after the card and before the opening, which is the only place that may use it.
    reason: MoodReason | None = None
    opening: MoodOpening | None


class MoodReminderCard(StrictModel):
    id: UUID
    action_id: UUID
    entry_id: UUID
    local_date: date
    text: str
    time_zone: str
    published_at: datetime


class LegacyMoodReminderOccurrence(StrictModel):
    card: MoodReminderCard | None = None


class MoodReminderOccurrence(StrictModel):
    id: UUID
    action_id: UUID
    local_date: date
    time_zone: str
    action_revision: int = Field(ge=1)
    scheduled_at: AwareDatetime
    generation_deadline: AwareDatetime
    expires_at: AwareDatetime
    forced: bool = False
    status: MoodReminderStatus
    claim_id: UUID | None = None
    claimed_at: AwareDatetime | None = None
    entry_id: UUID | None = None
    preparation_generation_id: UUID | None = None
    provider_attempts: int = Field(default=0, ge=0, le=MAX_REMINDER_ATTEMPTS)
    reason: MoodReminderReason | None = None
    finished_at: AwareDatetime | None = None
    card: MoodReminderCard | None = None

    @model_validator(mode="after")
    def validate_occurrence(self) -> "MoodReminderOccurrence":
        if self.id != mood_reminder_id(self.action_id, self.local_date):
            raise ValueError("Reminder identity must match its action and local date")
        if self.generation_deadline > self.expires_at:
            raise ValueError("Reminder generation cannot extend past expiry")
        if (self.claim_id is None) != (self.claimed_at is None):
            raise ValueError("Reminder claim must have an ID and start time")
        if self.status == "pending":
            if self.finished_at or self.card or self.reason:
                raise ValueError("Pending reminders cannot have an outcome")
            if self.preparation_generation_id is not None and (
                self.entry_id is None or self.preparation_generation_id != self.claim_id
            ):
                raise ValueError("A preparation claim requires an entry and the reminder claim ID")
            return self
        if self.claim_id or self.preparation_generation_id or self.finished_at is None:
            raise ValueError("Finished reminders cannot have a live claim")
        if self.status == "ready":
            if (
                self.card is None
                or self.reason
                or self.entry_id is None
                or self.card.id != self.id
                or self.card.action_id != self.action_id
                or self.card.entry_id != self.entry_id
                or self.card.local_date != self.local_date
                or self.card.time_zone != self.time_zone
                or self.card.published_at != self.finished_at
                or self.finished_at >= self.generation_deadline
            ):
                raise ValueError("Ready reminders require a matching card and entry")
        elif self.card is not None or self.reason is None:
            raise ValueError("Unpublished reminders require an outcome reason")
        elif self.status == "skipped" and self.reason != "luna_skip":
            raise ValueError("A skipped reminder requires Luna's skip decision")
        elif self.status == "failed" and self.reason not in (
            "not_configured",
            "timeout",
            "provider_error",
            "invalid_response",
            "context_error",
            "attempts_exhausted",
        ):
            raise ValueError("A failed reminder requires a generation failure reason")
        elif self.status == "cancelled" and self.reason not in (
            "schedule_changed",
            "window_ended",
            "entry_changed",
            "completed",
            "entry_deleted",
        ):
            raise ValueError("A cancelled reminder requires an eligibility reason")
        return self


type StoredMoodReminder = MoodReminderOccurrence | LegacyMoodReminderOccurrence


class StoredMoodReminderRecord(RootModel[StoredMoodReminder]):
    pass


class MoodReminderFeed(StrictModel):
    enabled: bool
    reminders: list[MoodReminderCard]


class MoodReminderPreference(StrictModel):
    enabled: bool
    expected_revision: int | None = Field(default=None, ge=1)


class MoodScheduleUpdate(StrictModel):
    cadence: Literal["daily", "weekdays", "weekly"]
    weekly_weekday: int | None = Field(ge=0, le=6)
    preferred_check_in_time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    preferred_time_zone: str = Field(min_length=1, max_length=120)
    reminders_enabled: bool | None = None
    expected_revision: int = Field(ge=1)


class MoodSchedulePreview(StrictModel):
    action: MoodAction
    reminder_service_available: bool
    next_reminder_state: Literal[
        "scheduled",
        "due",
        "off",
        "needs_schedule",
        "unavailable",
        "unsupported",
        "no_future_occurrence",
    ]
    next_reminder_at: datetime | None = None


class MoodReminderRun(StrictModel):
    status: Literal["ineligible", "pending", "ready", "skipped", "failed", "cancelled"]
    reminder_id: UUID | None = None
    reason: MoodReminderReason | None = None
