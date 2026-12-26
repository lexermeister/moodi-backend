from datetime import date, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.core.config import Settings
from app.main import create_app
from app.schemas.action_schedule import ActionSchedule
from app.schemas.session_insights import WEEKDAYS, SessionInsightsResult, SuggestedSchedule
from app.services.action_schedule import occurrence_schedule, repeat_label
from app.services.reminder_scheduler import ReminderSchedule
from tests.test_action_review_reminders import review_fixture
from tests.test_actions import generate_candidate, reviewed_settings
from tests.test_session_insights import FakeOpenAIClient, configured_client, upload_recording
from tests.test_todo_actions import todo_client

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


def suggest(**fields):
    return SuggestedSchedule.model_validate(
        {
            "date": MONDAY,
            "time": "19:15",
            "time_zone": "Asia/Dubai",
            "duration_days": None,
            **fields,
        }
    )


def test_a_mood_suggestion_saved_before_this_change_is_unchanged():
    saved = {"time": "20:30", "time_zone": "Asia/Dubai", "duration_days": 7}
    assert SuggestedSchedule.model_validate(saved).model_dump(mode="json") == saved


@pytest.mark.parametrize(
    "fields, repaired",
    [
        # The first date moves forward to a day the rhythm includes.
        ({"days": ["friday", "wednesday"]}, {"date": date(2026, 12, 30)}),
        ({"days": ["friday", "monday"]}, {"date": MONDAY, "days": ["monday", "friday"]}),
        ({"days": ["monday"], "every_days": 2}, {"days": ["monday"], "every_days": None}),
        # "Every two weeks, on Fridays" keeps its interval, and starts on a Friday.
        (
            {"days": ["friday"], "every_days": 14},
            {"days": [], "every_days": 14, "date": date(2027, 1, 1)},
        ),
        ({"days": ["friday"], "every_days": 7}, {"days": ["friday"], "every_days": None}),
        ({"days": list(WEEKDAYS), "every_days": 2}, {"days": [], "every_days": 2, "date": MONDAY}),
        ({"time_zone": "Dubai time"}, {"time_zone": None, "time": "19:15"}),
        ({"date": date(9999, 12, 31), "days": ["monday"]}, {"date": None, "days": ["monday"]}),
    ],
)
def test_a_slip_in_a_suggestion_is_repaired_instead_of_losing_the_summary(fields, repaired):
    suggestion = suggest(**fields)
    assert {key: getattr(suggestion, key) for key in repaired} == repaired


def suggesting_client(suggestions, *, todo_task=None):
    """The mock model suggests one schedule per candidate ID."""
    fake = todo_client()
    parse = fake.responses.parse

    def with_suggestions(**kwargs):
        response = parse(**kwargs)
        if kwargs["text_format"] is SessionInsightsResult:
            result = response.output_parsed
            result.action_candidates[:] = [
                item.model_copy(
                    update={"suggested_schedule": suggestions.get(item.id)}
                    | ({"exact_task": todo_task} if todo_task and item.id == "C2" else {})
                )
                for item in result.action_candidates
            ]
        return response

    fake.responses.parse = with_suggestions
    return fake


def summary(client, session_date):
    recording = upload_recording(client)
    base = f"/recordings/{recording['id']}"
    client.post(f"{base}/transcription").raise_for_status()
    response = client.post(
        f"{base}/insights?include_todos=true", json={"session_date": session_date.isoformat()}
    )
    assert response.status_code == 200, response.text
    draft = response.json()
    return base, draft, {item["id"]: item for item in draft["result"]["action_candidates"]}


def test_new_summaries_suggest_a_schedule_for_any_kind_of_action(recordings_dir):
    fake = suggesting_client(
        {
            "C1": suggest(date=MONDAY, time="21:00", days=WEEK, duration_days=14),
            "C2": suggest(date=MONDAY + timedelta(days=4), time=None, time_zone=None),
            "C3": suggest(date=MONDAY - timedelta(days=1), time_required=True),
        }
    )
    with configured_client(recordings_dir, fake) as client:
        _, draft, found = summary(client, MONDAY)
    assert draft["prompt_version"] == "v0.14.0"
    assert found["C1"]["suggested_schedule"] == {
        "date": "2026-12-28",
        "time": "21:00",
        "time_zone": "Asia/Dubai",
        "days": WEEK,
        "duration_days": 14,
    }
    meeting = next(item for item in found.values() if "meeting" in item["exact_task"])
    assert meeting["suggested_schedule"]["date"] == "2027-01-01"
    assert "time_required" not in meeting["suggested_schedule"]
    # A date before the session cannot be right. The person is asked for one instead.
    form = next(item for item in found.values() if "form" in item["exact_task"])
    assert form["suggested_schedule"]["time_required"] is True
    assert form["suggested_schedule"].get("date") is None


def test_a_condition_with_its_own_window_gets_no_due_date(recordings_dir):
    fake = suggesting_client(
        {"C2": suggest(date=MONDAY + timedelta(days=7), time=None)},
        todo_task="If my manager replies before we meet next, schedule a meeting",
    )
    parse = fake.responses.parse

    def before_next_session(**kwargs):
        response = parse(**kwargs)
        if kwargs["text_format"] is SessionInsightsResult:
            result = response.output_parsed
            result.action_candidates[:] = [
                item.model_copy(update={"timing": "before we meet next"})
                if item.id == "C2"
                else item
                for item in result.action_candidates
                if item.id in ("C1", "C2", "C3")
            ]
            result.sections[0].bullets[0].candidate_ids = ["C1", "C2", "C3"]
        return response

    fake.responses.parse = before_next_session
    fake.transcriptions.create = lambda **_: SimpleNamespace(
        text="",
        segments=[
            SimpleNamespace(speaker="a", text="What will you do?"),
            SimpleNamespace(speaker="b", text="I want to understand my anxiety."),
            SimpleNamespace(speaker="a", text="Is there anything else to do before we meet next?"),
            SimpleNamespace(
                speaker="b",
                text="I'll schedule a meeting with my manager by Friday. I'll send the form. "
                "All before we meet next.",
            ),
        ],
        languages=[SimpleNamespace(code="en")],
    )
    with configured_client(recordings_dir, fake) as client:
        _, _, found = summary(client, MONDAY)
    conditional = next(item for item in found.values() if "manager replies" in item["exact_task"])
    assert conditional["timing"] is None
    assert "suggested_schedule" not in conditional


@pytest.fixture
def client(recordings_dir):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(config, FakeOpenAIClient())) as test_client:
        yield test_client


def timed_review(client, kind, *, time_required=True):
    review, confirmation, context, payload, day = review_fixture(client, kind)
    del payload["reminder"]
    insights = client.app.state.action_service.insights_service.load_completed(None)
    insights.result.action_candidates[0] = insights.result.action_candidates[0].model_copy(
        update={"suggested_schedule": suggest(date=day, time_required=time_required)}
    )
    client.app.state.action_service.insights_service = SimpleNamespace(
        load_completed=lambda _: insights
    )
    schedule = {"date": day.isoformat(), "time": "19:15", "time_zone": "Asia/Dubai"}
    return f"{review}/review", confirmation, context, payload, schedule


@pytest.mark.parametrize("kind", ["todo", "activity", "practice"])
def test_an_action_that_needs_a_time_is_not_added_without_one(client, kind):
    review, confirmation, context, payload, schedule = timed_review(client, kind)
    for missing in (None, schedule | {"time": None}, schedule | {"date": None}):
        refused = client.put(review, json=payload | {"schedule": missing})
        assert refused.status_code == 422
        assert refused.json()["detail"] == "This action needs a date and a time."
    assert client.get("/actions").json() == {"actions": []}

    added = client.put(review, json=payload | {"schedule": schedule})
    assert added.status_code == 200, added.text
    action = added.json()["action"]
    assert action["time_required"] is True
    client.put(confirmation, json=context).raise_for_status()

    path = f"/actions/{action['id']}/action-schedule"
    for missing in ({"time": None}, {"date": None}):
        change = {
            "expected_revision": action["revision"],
            "schedule": action["schedule"] | missing,
        }
        assert client.put(path, json=change).status_code == 422
    if kind == "todo":
        due = {"due_date": None, "expected_revision": action["revision"]}
        assert client.put(f"/actions/{action['id']}/due-date", json=due).status_code == 422
    moved = client.put(
        path,
        json={
            "expected_revision": action["revision"],
            "schedule": action["schedule"] | {"time": "20:00"},
        },
    )
    assert moved.status_code == 200, moved.text
    assert moved.json()["action"]["schedule"]["time"] == "20:00"


@pytest.mark.parametrize("kind", ["todo", "activity", "practice"])
def test_a_time_stays_optional_when_the_agreement_does_not_need_one(client, kind):
    review, _, _, payload, schedule = timed_review(client, kind, time_required=False)
    added = client.put(review, json=payload | {"schedule": schedule | {"time": None}})
    assert added.status_code == 200, added.text
    assert "time_required" not in added.json()["action"]


def test_an_action_can_be_declined_without_a_time(client):
    review, _, _, payload, _ = timed_review(client, "todo")
    declined = client.put(review, json=payload | {"disposition": "reject", "settings": None})
    assert declined.status_code == 200, declined.text


def test_a_mood_check_in_that_needs_a_time_is_not_added_without_one(recordings_dir):
    required = suggest(days=WEEK, time_required=True)
    with configured_client(recordings_dir, suggesting_client({"C1": required})) as client:
        recording, draft = generate_candidate(client)
        item = draft["result"]["action_candidates"][0]
        path = f"/recordings/{recording['id']}/action-candidates/{item['id']}/review"
        payload = {
            "draft_id": draft["draft_id"],
            "source_version": draft["source_version"],
            "disposition": "activate",
            "settings": reviewed_settings(item),
        }
        schedule = {"date": "2026-12-28", "time_zone": "Asia/Dubai", "days": WEEK}
        assert client.put(path, json=payload).status_code == 422
        assert client.put(path, json=payload | {"schedule": schedule}).status_code == 422
        added = client.put(path, json=payload | {"schedule": schedule | {"time": "19:15"}})
        assert added.status_code == 200, added.text
        assert added.json()["action"]["time_required"] is True
