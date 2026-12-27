from datetime import date
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, field_validator, model_validator

from app.schemas.private_history import Schedule
from app.schemas.session_insights import StrictModel

type ReminderCategory = Literal["sessions", "check_ins", "actions"]


def reminder_id_for_day(action_id: UUID, day: date) -> UUID:
    return uuid5(NAMESPACE_URL, f"moodi:reminder:{action_id}:{day}")


class ReminderPreferences(StrictModel):
    sessions: bool = True
    check_ins: bool = True
    actions: bool = True


class ReminderPreferenceUpdate(StrictModel):
    enabled: bool


class ReminderTiming(StrictModel):
    time: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    time_zone: str = Field(min_length=1, max_length=120)
    state: Literal["enabled", "paused", "disabled"] = "enabled"

    @field_validator("time_zone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Choose a valid IANA timezone") from error
        return value


class TodoReminderRule(ReminderTiming):
    date: date


class TodoReminderUpdate(StrictModel):
    rule: TodoReminderRule
    expected_revision: int = Field(ge=1)


class TodoReminder(TodoReminderRule):
    id: UUID
    published_at: AwareDatetime | None = None


class TodoReminderSettings(StrictModel):
    available: bool
    confirmed: bool
    category_enabled: bool
    revision: int
    reminder: TodoReminder | None


class TodoReminderCard(StrictModel):
    id: UUID
    action_id: UUID
    text: str
    context: str
    title: str | None = None
    expires_at: AwareDatetime
    published_at: AwareDatetime | None = None
    local_date: date | None = Field(default=None, exclude_if=lambda value: value is None)
    time_zone: str | None = Field(default=None, exclude_if=lambda value: value is None)


type RecurringActionKind = Literal["activity", "practice"]


class RecurringReminderRule(ReminderTiming):
    cadence: Literal["daily", "weekdays", "weekly"]
    weekly_weekday: int | None = Field(default=None, ge=0, le=6)

    @model_validator(mode="after")
    def validate_weekday(self) -> "RecurringReminderRule":
        if (self.cadence == "weekly") != (self.weekly_weekday is not None):
            raise ValueError("Choose a weekday for a weekly reminder")
        return self


class RecurringReminderUpdate(StrictModel):
    rule: RecurringReminderRule
    expected_revision: int = Field(ge=0)


class PublishedRecurringReminder(StrictModel):
    local_date: date
    published_at: AwareDatetime
    scheduled_at: AwareDatetime | None = Field(default=None, exclude_if=lambda value: value is None)


class RecurringReminderRecord(StrictModel):
    rule: RecurringReminderRule
    revision: int = Field(ge=1)
    published: PublishedRecurringReminder | None = None


class RecurringReminderSettings(StrictModel):
    available: bool
    confirmed: bool
    category_enabled: bool
    revision: int
    reminder: RecurringReminderRule | None


class RecurringReminderCard(TodoReminderCard):
    local_date: date
    time_zone: str


class SessionAppointment(Schedule):
    time_zone: str = Field(min_length=1, max_length=120)

    @field_validator("time_zone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        return ReminderTiming.valid_zone(value)


class SessionAppointmentUpdate(SessionAppointment):
    """`expected` is the appointment this replaces, or null. Left out, nothing is compared."""

    expected: SessionAppointment | None = None


class SessionReminderUpdate(StrictModel):
    enabled: bool
    lead_hours: Literal[1, 24, 48]


class SessionReminderSettings(SessionReminderUpdate):
    enabled: bool = False
    lead_hours: Literal[1, 24, 48] = 24
    appointment: SessionAppointment | None = None
    eligible_from: AwareDatetime | None = None
    id: UUID | None = None
    published_at: AwareDatetime | None = None


class SessionReminderCard(StrictModel):
    id: UUID
    text: str
    context: str
    expires_at: AwareDatetime
    published_at: AwareDatetime | None = None
    kind: Literal["session"] = "session"
