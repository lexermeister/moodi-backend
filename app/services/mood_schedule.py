from datetime import date, timedelta
from zoneinfo import ZoneInfo

from app.schemas.actions import MoodAction
from app.services.action_schedule import occurrence_schedule
from app.services.reminder_scheduler import ReminderSchedule, cadence_weekdays


def schedule_dates(action: MoodAction) -> tuple[date | None, date | None]:
    settings = action.settings
    start, end = settings.start_date, settings.end_date
    if settings.duration_kind == "fixed":
        start = start or action.created_at.date()
        end = end or start + timedelta(days=(settings.duration_days or 1) - 1)
    return start, end


def reminder_schedule(action: MoodAction) -> ReminderSchedule | None:
    settings = action.settings
    if action.schedule:
        clock = action.schedule.time or action.schedule.date_only_time
        return occurrence_schedule(action.schedule, clock) if clock else None
    if not (settings.cadence and settings.preferred_check_in_time and settings.preferred_time_zone):
        return None
    start, end = schedule_dates(action)
    return ReminderSchedule(
        cadence_weekdays(settings.cadence, settings.weekly_weekday),
        None,
        settings.preferred_check_in_time,
        ZoneInfo(settings.preferred_time_zone),
        start,
        end,
    )


def mood_occurs_on(action: MoodAction, day: date) -> bool:
    """Match Home's planned check-in days, even when reminders are off."""
    if action.schedule:
        planned = occurrence_schedule(action.schedule, action.schedule.time or "00:00")
        return planned is None or planned.includes(day)
    start, end = schedule_dates(action)
    settings = action.settings
    weekdays = cadence_weekdays(settings.cadence or "", settings.weekly_weekday)
    return not (
        (start and day < start)
        or (end and day > end)
        or (weekdays is not None and day.weekday() not in weekdays)
    )
