from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.schemas.actions import MoodAction


def schedule_dates(action: MoodAction) -> tuple[date | None, date | None]:
    settings = action.settings
    start, end = settings.start_date, settings.end_date
    if settings.duration_kind == "fixed":
        start = start or action.created_at.date()
        end = end or start + timedelta(days=(settings.duration_days or 1) - 1)
    return start, end


def has_mood_schedule(action: MoodAction) -> bool:
    settings = action.settings
    return bool(
        settings.cadence and settings.preferred_check_in_time and settings.preferred_time_zone
    )


def eligible_schedule_date(action: MoodAction, day: date) -> bool:
    start, end = schedule_dates(action)
    settings = action.settings
    return not (
        (start and day < start)
        or (end and day > end)
        or (settings.cadence == "weekdays" and day.weekday() >= 5)
        or (settings.cadence == "weekly" and day.weekday() != settings.weekly_weekday)
    )


def scheduled_instant(day: date, clock_time: str, zone: ZoneInfo) -> datetime | None:
    # First occurrence at the autumn overlap. At the spring gap, advance to the
    # first valid wall-clock minute in the same local day.
    local = datetime.combine(day, time.fromisoformat(clock_time))
    while local.date() == day:
        candidate = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if candidate.astimezone(zone).replace(tzinfo=None) == local:
            return candidate
        if local.date() == date.max and local.time() >= time(23, 59):
            break
        local += timedelta(minutes=1)
    return None


def local_day_expiry(day: date, zone: ZoneInfo) -> datetime:
    # Some timezone transitions skip midnight or even the following calendar day.
    while day < date.max:
        day += timedelta(days=1)
        instant = scheduled_instant(day, "00:00", zone)
        if instant is not None:
            return instant
    return datetime.max.replace(tzinfo=UTC)
