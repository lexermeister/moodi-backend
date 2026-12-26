from collections.abc import Mapping
from datetime import date as CalendarDate
from typing import Any, Literal

from pydantic import Field, model_validator

from app.schemas.reminders import ReminderTiming
from app.schemas.session_insights import WEEKDAYS, StrictModel, Weekday

type ActionCadence = Literal["daily", "weekdays", "weekly"]
type ActionAlert = Literal["off", "at", "before_15", "before_60", "before_day", "custom", "legacy"]
CLOCK = r"^(?:[01]\d|2[0-3]):[0-5]\d$"
CADENCE_DAYS: dict[str, tuple[Weekday, ...]] = {"daily": WEEKDAYS, "weekdays": WEEKDAYS[:5]}


def _legacy_repeat(days: list[Weekday], every_days: int | None) -> ActionCadence | None:
    """The nearest value an older app understands. It can name the wrong days, but it loads."""
    if every_days is None and not days:
        return None
    for cadence, cadence_days in CADENCE_DAYS.items():
        if tuple(days) == cadence_days:
            return cadence
    return "weekly"


class CustomActionAlert(ReminderTiming):
    date: CalendarDate
    state: Literal["enabled"] = "enabled"


class ActionSchedule(StrictModel):
    date: CalendarDate | None = None
    time: str | None = Field(default=None, pattern=CLOCK)
    time_zone: str = Field(min_length=1, max_length=120)
    # Follows days and every_days. Saved schedules and installed apps still use it.
    repeat: ActionCadence | None = None
    days: list[Weekday] = Field(default_factory=list)
    every_days: int | None = Field(default=None, ge=2, le=30)
    end_date: CalendarDate | None = None
    alert: ActionAlert = "off"
    date_only_time: str | None = Field(default=None, pattern=CLOCK)
    custom: CustomActionAlert | None = None

    @model_validator(mode="before")
    @classmethod
    def align_repeat(cls, data: Any) -> Any:
        if not isinstance(data, Mapping):
            return data
        days, every_days = data.get("days") or [], data.get("every_days")
        if not isinstance(days, list) or not all(day in WEEKDAYS for day in days):
            return data
        days = [day for day in WEEKDAYS if day in days]
        repeat = data.get("repeat")
        # An older app returns the fields it does not know untouched, so its own repeat wins when
        # they differ. Its weekly repeat always means the weekday of the first date.
        if "repeat" in data and (
            repeat != _legacy_repeat(days, every_days) or (repeat == "weekly" and len(days) == 1)
        ):
            every_days, days = None, list(CADENCE_DAYS.get(repeat, ()))
            if repeat == "weekly" and (first := data.get("date")):
                try:
                    first = CalendarDate.fromisoformat(str(first))
                except ValueError:
                    return data
                days = [WEEKDAYS[first.weekday()]]
        return {
            **data,
            "days": days,
            "every_days": every_days,
            "repeat": _legacy_repeat(days, every_days) or repeat,
        }

    @model_validator(mode="after")
    def validate_schedule(self) -> "ActionSchedule":
        ReminderTiming.valid_zone(self.time_zone)
        if self.repeat and self.date is None:
            raise ValueError("Choose the first date to repeat this action")
        if self.days and self.every_days:
            raise ValueError("Repeat on chosen days or every few days, not both")
        if self.days and self.date and WEEKDAYS[self.date.weekday()] not in self.days:
            raise ValueError("Choose a first date on one of the repeat days")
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
