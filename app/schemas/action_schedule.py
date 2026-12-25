from datetime import date as CalendarDate
from typing import Literal

from pydantic import Field, model_validator

from app.schemas.reminders import ReminderTiming
from app.schemas.session_insights import StrictModel

type ActionCadence = Literal["daily", "weekdays", "weekly"]
type ActionAlert = Literal["off", "at", "before_15", "before_60", "before_day", "custom", "legacy"]
CLOCK = r"^(?:[01]\d|2[0-3]):[0-5]\d$"


class CustomActionAlert(ReminderTiming):
    date: CalendarDate
    state: Literal["enabled"] = "enabled"


class ActionSchedule(StrictModel):
    date: CalendarDate | None = None
    time: str | None = Field(default=None, pattern=CLOCK)
    time_zone: str = Field(min_length=1, max_length=120)
    repeat: ActionCadence | None = None
    end_date: CalendarDate | None = None
    alert: ActionAlert = "off"
    date_only_time: str | None = Field(default=None, pattern=CLOCK)
    custom: CustomActionAlert | None = None

    @model_validator(mode="after")
    def validate_schedule(self) -> "ActionSchedule":
        ReminderTiming.valid_zone(self.time_zone)
        if self.repeat and self.date is None:
            raise ValueError("Choose the first date to repeat this action")
        if self.repeat == "weekdays" and self.date and self.date.weekday() >= 5:
            raise ValueError("Choose a weekday as the first date")
        if self.end_date and (not self.repeat or self.date is None or self.end_date < self.date):
            raise ValueError("End repeat must be on or after the first date")
        dates = (self.date, self.end_date, self.custom.date if self.custom else None)
        if any(day and day.year in (1, 9999) for day in dates):
            raise ValueError("Choose a date between years 2 and 9998")
        if self.alert == "custom" and (self.custom is None or self.repeat):
            raise ValueError("Choose a custom date and time for a one-off reminder")
        if self.alert in ("at", "before_15", "before_60", "before_day") and (
            self.date is None or (self.time is None and self.date_only_time is None)
        ):
            raise ValueError("Choose a date and time for this reminder")
        if self.alert in ("before_15", "before_60") and self.time is None:
            raise ValueError("Choose a scheduled time for this reminder")
        return self


class ActionScheduleUpdate(StrictModel):
    schedule: ActionSchedule
    expected_revision: int = Field(ge=1)
