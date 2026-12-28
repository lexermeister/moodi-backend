import json
from datetime import UTC, date, datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.action_schedule import ActionSchedule
from app.schemas.mood_reminders import MoodReminderDecision
from app.schemas.pre_session_insights import PreSessionRequest
from app.services.action_schedule import action_alert_window
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.test_action_review_reminders import review_fixture, use_clock
from tests.test_actions import generate_candidate
from tests.test_mood_reminders import ReminderClient, confirm
from tests.test_mood_setup import setup_request
from tests.test_session_insights import FakeOpenAIClient
from tests.test_session_insights_review import review_payload


def local_clock(day, hour, minute=0, zone="Europe/Belgrade"):
    return datetime.combine(day, time(hour, minute), ZoneInfo(zone)).astimezone(UTC)


def review_schedule(client, kind, *, schedule_fields):
    review, confirmation, context, payload, day = review_fixture(client, kind)
    del payload["reminder"]
    schedule = {"date": day.isoformat(), "time_zone": "Europe/Belgrade", **schedule_fields}
    if kind == "todo":
        payload["settings"]["due_date"] = schedule["date"]
    added = client.put(f"{review}/review", json=payload | {"schedule": schedule})
    assert added.is_success, added.text
    assert (
        client.put(f"{review}/review", json=payload | {"schedule": schedule}).json() == added.json()
    )
    action = added.json()["action"]
    path = f"/actions/{action['id']}"
    settings = client.get(f"{path}/action-schedule").json()
    assert settings["action"]["schedule"] == action["schedule"]
    assert settings["confirmed"] is False
    return path, confirmation, context, day, action


def save(client, path, action, **changes):
    response = client.put(
        f"{path}/action-schedule",
        json={"expected_revision": action["revision"], "schedule": action["schedule"] | changes},
    )
    assert response.is_success, response.text
    return response.json()["action"]


def test_date_only_and_relative_todo_alerts_remain_distinct(recordings_dir):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        state = client.app.state
        path, confirmation, context, day, action = review_schedule(
            client,
            "todo",
            schedule_fields={"alert": "at", "date_only_time": "09:00"},
        )
        now = local_clock(day - timedelta(days=2), 12)
        use_clock(state, lambda: now)
        assert action["settings"]["due_date"] == day.isoformat()
        assert action["schedule"]["time"] is None
        assert action["reminder"]["time"] == "09:00"
        client.put(confirmation, json=context).raise_for_status()
        invalid = client.put(
            f"{path}/action-schedule",
            json={
                "expected_revision": action["revision"],
                "schedule": action["schedule"] | {"repeat": "daily", "date": None},
            },
        )
        assert invalid.status_code == 422
        action = save(client, path, action, time="00:15", alert="before_60")
        old = action
        new_date = day + timedelta(days=1)
        action = save(client, path, action, date=new_date.isoformat(), time_zone="America/New_York")
        assert action["reminder"]["date"] == day.isoformat()
        assert action["reminder"]["time"] == "23:15"
        assert (
            client.put(
                f"{path}/action-schedule",
                json={
                    "expected_revision": old["revision"],
                    "schedule": old["schedule"] | {"alert": "off"},
                },
            ).status_code
            == 409
        )
        now = local_clock(day - timedelta(days=1), 23, 15)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        now = local_clock(day, 23, 15, "America/New_York")
        state.reminder_scheduler.tick()
        state.reminder_scheduler.tick()
        [card] = client.get("/reminders").json()["reminders"]
        assert card["card"]["id"] == action["reminder"]["id"]
        action = save(client, path, action, alert="off")
        assert action["schedule"]["date"] == new_date.isoformat()
        assert action["schedule"]["time"] == "00:15"
        assert client.get("/reminders").json()["reminders"] == []


@pytest.mark.parametrize("kind", ["activity", "practice"])
def test_early_alert_for_an_occurrence_and_inclusive_end(recordings_dir, kind):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        state = client.app.state
        path, confirmation, context, day, action = review_schedule(
            client,
            kind,
            schedule_fields={"alert": "before_60", "time": "00:15", "repeat": "daily"},
        )
        now = local_clock(day - timedelta(days=1), 23, 15)
        use_clock(state, lambda: now)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        client.put(confirmation, json=context).raise_for_status()
        action = save(client, path, action, end_date=(day + timedelta(days=1)).isoformat())
        state.reminder_scheduler.tick()
        state.reminder_scheduler.tick()
        [first] = client.get("/reminders").json()["reminders"]
        assert first["card"]["local_date"] == day.isoformat()
        attempt = {
            "action_revision": action["revision"],
            "expected_revision": 0,
            "status": "confirmed",
            "outcome": "completed",
            "relevant_date": day.isoformat(),
        }
        if kind == "activity":
            attempt["selection"] = {
                "origin": "agreed",
                "source_ids": action["source_ids"],
                "label": action["settings"]["agreed_activity"],
            }
        client.put(f"{path}/{kind}-attempts/{uuid4()}", json=attempt).raise_for_status()
        assert client.get("/reminders").json()["reminders"] == []
        now += timedelta(days=1)
        state.reminder_scheduler.tick()
        [second] = client.get("/reminders").json()["reminders"]
        assert second["card"]["id"] != first["card"]["id"]
        assert second["card"]["local_date"] == (day + timedelta(days=1)).isoformat()
        now += timedelta(days=1, hours=1)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []


def test_custom_todo_alert_survives_schedule_edits_and_reload(recordings_dir):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    custom_day = (datetime.now(UTC).date() + timedelta(days=9)).isoformat()
    custom = {"date": custom_day, "time": "08:20", "time_zone": "Pacific/Auckland"}
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        path, confirmation, context, _, action = review_schedule(
            client,
            "todo",
            schedule_fields={"alert": "custom", "custom": custom},
        )
        client.put(confirmation, json=context).raise_for_status()
        now = datetime.now(UTC)
        use_clock(client.app.state, lambda: now)
        updated = save(client, path, action, date=None, time_zone="Europe/Paris")
        assert updated["reminder"] == action["reminder"]
        assert updated["schedule"]["date"] is None
        assert updated["schedule"]["custom"] == custom | {"state": "enabled"}
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        assert client.get(f"{path}/action-schedule").json()["action"] == updated


def test_date_only_mood_uses_its_day_and_never_alerts_before_confirmation(recordings_dir):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    provider = ReminderClient()
    parse = provider.responses.parse

    def include_brief_evidence(**kwargs):
        result = parse(**kwargs)
        if kwargs["text_format"] is MoodReminderDecision and result.output_parsed.opening:
            context = json.loads(kwargs["input"][1]["content"])
            opening = result.output_parsed.opening
            opening.source_ids = list(
                dict.fromkeys(opening.source_ids + context["required_brief_source_ids"])
            )
        return result

    provider.responses.parse = include_brief_evidence
    with TestClient(create_app_with_mocked_transcription(config, provider)) as client:
        recording, insights = generate_candidate(client)
        base = f"/recordings/{recording['id']}"
        client.put(
            f"{base}/insights/review",
            json=review_payload(
                insights,
                disposition="edited",
                displayed_text="You tried a walk after work.",
            ),
        ).raise_for_status()
        day = datetime.now(UTC).date() + timedelta(days=10)
        now = local_clock(day, 20)
        service = client.app.state.mood_reminder_service
        service.now = lambda: now
        payload = setup_request(insights, ["mood"])
        schedule = {
            "date": day.isoformat(),
            "date_only_time": "20:00",
            "time_zone": "Europe/Belgrade",
            "alert": "at",
            "repeat": "daily",
            "end_date": (day + timedelta(days=1)).isoformat(),
        }
        endpoint = f"{base}/action-candidates/C1/review"
        invalid = client.put(
            endpoint, json=payload | {"schedule": schedule | {"alert": "before_day"}}
        )
        assert invalid.status_code == 422
        action = (
            client.put(endpoint, json=payload | {"schedule": schedule})
            .raise_for_status()
            .json()["action"]
        )
        assert action["schedule"]["time"] is None
        client.app.state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        client.put(
            f"{base}/actions/confirmation",
            json={
                "draft_id": insights["draft_id"],
                "source_version": insights["source_version"],
            },
        ).raise_for_status()
        client.app.state.reminder_scheduler.tick()
        [first] = client.get("/reminders").json()["reminders"]
        card = first["card"]
        entry = (
            client.post(f"/reminders/check_in/{action['id']}/{card['id']}/open")
            .raise_for_status()
            .json()["entry"]
        )
        confirm(client, action, entry)
        assert client.get("/reminders").json()["reminders"] == []
        now += timedelta(days=1)
        client.app.state.reminder_scheduler.tick()
        [second] = client.get("/reminders").json()["reminders"]
        assert second["card"]["id"] != card["id"]


def test_wall_time_and_day_before_on_dst_transitions():
    gap = ActionSchedule(
        date=date(2027, 3, 28), time="02:30", time_zone="Europe/Belgrade", alert="at"
    )
    assert action_alert_window(gap, gap.date).scheduled_at == datetime(2027, 3, 28, 1, tzinfo=UTC)
    overlap = ActionSchedule(
        date=date(2027, 10, 31), time="02:30", time_zone="Europe/Belgrade", alert="at"
    )
    assert action_alert_window(overlap, overlap.date).scheduled_at == datetime(
        2027, 10, 31, 0, 30, tzinfo=UTC
    )
    next_day = ActionSchedule(
        date=date(2027, 3, 29), time="09:00", time_zone="Europe/Belgrade", alert="before_day"
    )
    assert action_alert_window(next_day, next_day.date).scheduled_at == datetime(
        2027, 3, 28, 7, tzinfo=UTC
    )


def test_repeating_todos_keep_independent_completions_and_alerts(recordings_dir):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        state = client.app.state
        path, confirmation, context, day, action = review_schedule(
            client,
            "todo",
            schedule_fields={"repeat": "daily", "time": "00:15", "alert": "before_60"},
        )
        now = local_clock(day - timedelta(days=1), 23, 15)
        use_clock(state, lambda: now)
        completion = f"{path}/completion/{day.isoformat()}"
        assert client.put(completion).status_code == 409
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        client.put(confirmation, json=context).raise_for_status()
        end = day + timedelta(days=1)
        action = save(client, path, action, end_date=end.isoformat())
        assert client.put(f"{path}/completion").status_code == 409
        assert client.put(f"{path}/completion/{end.isoformat()}").status_code == 409
        state.reminder_scheduler.tick()
        state.reminder_scheduler.tick()
        [first] = client.get("/reminders").json()["reminders"]
        assert first["kind"] == "todo"
        assert first["card"]["local_date"] == day.isoformat()
        action_id = action["id"]
        opened = f"/reminders/todo/{action_id}/{first['card']['id']}/open"
        assert client.post(opened).status_code == 200
        completed = client.put(completion).raise_for_status().json()
        assert completed["completed_at"] is None
        assert completed["revision"] == action["revision"]
        assert len(completed["occurrence_completions"]) == 1
        assert client.put(completion).json() == completed
        assert client.post(opened).status_code == 410
        assert client.get("/reminders").json()["reminders"] == []
        now += timedelta(days=1)
        state.reminder_scheduler.tick()
        [second] = client.get("/reminders").json()["reminders"]
        assert second["card"]["local_date"] == end.isoformat()
        assert second["card"]["id"] != first["card"]["id"]
        completed = client.put(f"{path}/completion/{end.isoformat()}").raise_for_status().json()
        assert [entry["local_date"] for entry in completed["occurrence_completions"]] == [
            day.isoformat(),
            end.isoformat(),
        ]
        assert completed["completed_at"] is None
        now += timedelta(days=1)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        assert (
            client.put(f"{path}/completion/{(end + timedelta(days=1)).isoformat()}").status_code
            == 409
        )
        action = save(client, path, completed, alert="off")
        assert action["occurrence_completions"] == completed["occurrence_completions"]
        evidence = state.pre_session_insights_service._evidence(
            PreSessionRequest(time_zone="Europe/Belgrade"), now
        ).evidence
        todo_evidence = [entry for entry in evidence if entry["kind"] == "todo_completion"]
        assert [entry["date"] for entry in todo_evidence] == [day.isoformat(), end.isoformat()]
        assert len({entry["id"] for entry in todo_evidence}) == 2

    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        assert (
            client.get(path).json()["occurrence_completions"] == completed["occurrence_completions"]
        )


def test_repeating_todo_weekly_day_and_no_reminder(recordings_dir):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        path, confirmation, context, day, action = review_schedule(
            client, "todo", schedule_fields={"repeat": "weekly", "alert": "off"}
        )
        client.put(confirmation, json=context).raise_for_status()
        now = local_clock(day, 12)
        use_clock(client.app.state, lambda: now)
        assert client.put(f"{path}/completion/{day.isoformat()}").is_success
        now += timedelta(days=1)
        assert (
            client.put(f"{path}/completion/{(day + timedelta(days=1)).isoformat()}").status_code
            == 409
        )
        now += timedelta(days=6)
        second = (
            client.put(f"{path}/completion/{(day + timedelta(days=7)).isoformat()}")
            .raise_for_status()
            .json()
        )
        assert len(second["occurrence_completions"]) == 2
        assert client.get("/reminders").json()["reminders"] == []
