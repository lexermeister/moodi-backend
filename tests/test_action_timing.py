from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from app.schemas.action_schedule import ActionSchedule
from app.services.action_schedule import occurrence_schedule, repeat_label
from app.services.reminder_scheduler import ReminderSchedule

MONDAY = date(2026, 12, 28)
WORKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday"]
WEEK = [*WORKDAYS, "saturday", "sunday"]


def plan(**fields):
    return ActionSchedule.model_validate({"date": MONDAY, "time_zone": "Asia/Dubai", **fields})


def offsets(schedule, span=15):
    occurrences = occurrence_schedule(schedule, "09:00")
    return [day for day in range(span) if occurrences.includes(MONDAY + timedelta(days=day))]


@pytest.mark.parametrize(
    "fields, legacy, expected, label",
    [
        ({}, None, [0], None),
        ({"days": WEEK}, "daily", list(range(15)), "Daily"),
        ({"days": WORKDAYS}, "weekdays", [0, 1, 2, 3, 4, 7, 8, 9, 10, 11, 14], "Weekdays"),
        ({"days": ["monday"]}, "weekly", [0, 7, 14], "Weekly on Monday"),
        (
            {"days": ["friday", "monday", "wednesday"]},
            "weekly",
            [0, 2, 4, 7, 9, 11, 14],
            "Mon, Wed, Fri",
        ),
        ({"every_days": 2}, "weekly", [0, 2, 4, 6, 8, 10, 12, 14], "Every 2 days"),
        ({"every_days": 14}, "weekly", [0, 14], "Every 2 weeks"),
    ],
)
def test_repeats_cover_chosen_days_and_intervals(fields, legacy, expected, label):
    schedule = plan(**fields)
    assert schedule.repeat == legacy
    assert offsets(schedule) == expected
    assert repeat_label(schedule) == label
    # Saving and loading changes nothing.
    assert ActionSchedule.model_validate_json(schedule.model_dump_json()) == schedule


def test_an_end_date_closes_every_kind_of_repeat():
    end = MONDAY + timedelta(days=5)
    assert offsets(plan(days=["monday", "friday"], end_date=end)) == [0, 4]
    assert offsets(plan(every_days=2, end_date=end)) == [0, 2, 4]


@pytest.mark.parametrize(
    "repeat, days",
    [("daily", WEEK), ("weekdays", WORKDAYS), ("weekly", ["monday"]), (None, [])],
)
def test_saved_schedules_and_older_requests_without_days_still_work(repeat, days):
    schedule = plan(repeat=repeat)
    assert (schedule.repeat, schedule.days, schedule.every_days) == (repeat, days, None)


def test_an_older_app_can_edit_a_schedule_it_only_partly_understands():
    # It sends back every field it received, and changes only the ones it knows.
    mixed = plan(days=["monday", "thursday"]).model_dump(mode="json")
    assert ActionSchedule.model_validate(mixed | {"time": "10:00"}).days == ["monday", "thursday"]
    assert ActionSchedule.model_validate(mixed | {"repeat": "daily"}).days == WEEK
    assert ActionSchedule.model_validate(mixed | {"repeat": None}).days == []
    interval = plan(every_days=3).model_dump(mode="json")
    assert ActionSchedule.model_validate(interval | {"time": "10:00"}).every_days == 3
    changed = ActionSchedule.model_validate(interval | {"repeat": "weekdays"})
    assert (changed.days, changed.every_days) == (WORKDAYS, None)
    weekly = plan(repeat="weekly").model_dump(mode="json")
    moved = ActionSchedule.model_validate(weekly | {"date": "2026-12-30"})
    assert moved.days == ["wednesday"]


@pytest.mark.parametrize(
    "fields",
    [
        {"days": ["monday"], "date": None},
        {"every_days": 2, "date": None},
        {"repeat": "weekly", "date": None},
        {"days": ["tuesday"]},
        {"days": ["someday"]},
        {"days": ["monday"], "every_days": 2},
        {"every_days": 1},
        {"every_days": 31},
        {"every_days": 2, "end_date": date(2026, 12, 27)},
        {"end_date": date(2026, 12, 30)},
        {"days": ["monday"], "alert": "custom", "custom": None},
    ],
)
def test_impossible_repeats_are_refused(fields):
    with pytest.raises(ValidationError):
        plan(**fields)


def test_an_interval_needs_a_first_date_to_count_from():
    zone = ZoneInfo("Asia/Dubai")
    assert not ReminderSchedule(None, 2, "09:00", zone, MONDAY, None).includes(
        MONDAY + timedelta(days=1)
    )
