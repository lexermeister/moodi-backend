from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.schemas.action_schedule import ActionSchedule
from app.schemas.session_insights import WEEKDAYS
from app.services.reminder_scheduler import (
    ReminderSchedule,
    ReminderWindow,
    local_day_expiry,
    one_off_window,
    scheduled_instant,
)


def occurrence_schedule(schedule: ActionSchedule, clock: str) -> ReminderSchedule | None:
    first = schedule.date
    if first is None:
        return None
    return ReminderSchedule(
        frozenset(WEEKDAYS.index(day) for day in schedule.days) if schedule.days else None,
        schedule.every_days,
        clock,
        ZoneInfo(schedule.time_zone),
        first,
        schedule.end_date if schedule.repeat else first,
    )


def repeat_label(schedule: ActionSchedule) -> str | None:
    if schedule.every_days:
        weeks, days = divmod(schedule.every_days, 7)
        if days:
            return f"Every {schedule.every_days} days"
        return "Weekly" if weeks == 1 else f"Every {weeks} weeks"
    if schedule.repeat == "weekly" and len(schedule.days) > 1:
        return ", ".join(day[:3].capitalize() for day in schedule.days)
    if schedule.repeat == "weekly":
        return f"Weekly on {schedule.days[0].capitalize()}"
    return schedule.repeat and schedule.repeat.capitalize()


def action_alert_window(schedule: ActionSchedule, day: date) -> ReminderWindow | None:
    if schedule.alert == "custom" and schedule.custom is not None:
        custom = schedule.custom
        return one_off_window(custom.date, custom.time, ZoneInfo(custom.time_zone))
    if schedule.alert in ("off", "legacy"):
        return None
    clock = schedule.time or schedule.date_only_time
    occurrences = occurrence_schedule(schedule, clock) if clock else None
    if occurrences is None or not occurrences.includes(day):
        return None
    zone = occurrences.zone
    if schedule.alert == "before_day":
        instant = scheduled_instant(day - timedelta(days=1), occurrences.clock_time, zone)
    else:
        instant = scheduled_instant(day, occurrences.clock_time, zone)
        if instant is not None:
            instant -= timedelta(minutes={"before_15": 15, "before_60": 60}.get(schedule.alert, 0))
    if instant is None:
        return None
    return ReminderWindow(instant, local_day_expiry(day, zone))


def alert_occurrence(schedule: ActionSchedule, now: datetime) -> tuple[date, ReminderWindow] | None:
    """Identify the action's date, including alerts delivered before local midnight."""
    today = now.astimezone(ZoneInfo(schedule.time_zone)).date()
    if schedule.alert == "custom" and schedule.custom:
        day = schedule.date or schedule.custom.date
        window = action_alert_window(schedule, day)
        return (day, window) if window and window.scheduled_at <= now < window.expires_at else None
    # Prefer the newest delivery if an early alert overlaps yesterday's remaining card.
    for day in (today + timedelta(days=1), today):
        window = action_alert_window(schedule, day)
        if window and window.scheduled_at <= now < window.expires_at:
            return day, window
    return None


def one_off_alert(schedule: ActionSchedule) -> ReminderWindow | None:
    day = schedule.custom.date if schedule.alert == "custom" and schedule.custom else schedule.date
    return action_alert_window(schedule, day) if day and not schedule.repeat else None
