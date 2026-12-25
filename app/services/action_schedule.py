from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.schemas.action_schedule import ActionSchedule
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
        schedule.repeat or "once",
        first.weekday() if schedule.repeat == "weekly" else None,
        clock,
        ZoneInfo(schedule.time_zone),
        first,
        schedule.end_date if schedule.repeat else first,
    )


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
