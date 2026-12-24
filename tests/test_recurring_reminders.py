from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from tests.test_activity_actions import candidate as activity_candidate
from tests.test_practice_actions import candidate as practice_candidate
from tests.test_session_insights import FakeOpenAIClient, upload_recording


@pytest.mark.parametrize(
    ("kind", "cadence", "weekday", "interval"),
    [
        ("activity", "weekdays", None, 1),
        ("practice", "weekly", 3, 7),
    ],
)
def test_recurring_reminders_follow_the_logged_local_date(
    recordings_dir, kind, cadence, weekday, interval
):
    settings = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    # Thursday at 00:00 in Belgrade is still Wednesday in UTC.
    now = datetime(2026, 12, 9, 22, 59, tzinfo=UTC)
    with TestClient(create_app(settings, transcription_client=FakeOpenAIClient())) as client:
        state = client.app.state
        state.recurring_reminder_service.now = lambda: now
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        item = activity_candidate("specific") if kind == "activity" else practice_candidate()
        state.action_service.insights_service = SimpleNamespace(
            load_completed=lambda _: SimpleNamespace(
                draft_id="draft",
                source_version="source",
                result=SimpleNamespace(action_candidates=[item]),
            )
        )
        context = {"draft_id": "draft", "source_version": "source"}
        action_settings = {"exact_task": item.exact_task}
        if kind == "activity":
            action_settings.update(assignment_kind="specific", agreed_activity=item.agreed_activity)
        else:
            action_settings.update(technique=item.technique)
        review = client.put(
            f"{base}/action-candidates/{item.id}/review",
            json={**context, "disposition": "activate", "settings": action_settings},
        )
        assert review.status_code == 200, review.text
        action = review.json()["action"]
        path = f"/actions/{action['id']}"
        reminder = f"{path}/recurring-reminder"
        payload = {
            "expected_revision": 0,
            "rule": {
                "time": "00:00",
                "time_zone": "Europe/Belgrade",
                "cadence": cadence,
                "weekly_weekday": weekday,
            },
        }
        assert client.get("/reminders/action-targets").json() == []
        assert client.put(reminder, json=payload).status_code == 409
        assert client.put(f"{base}/actions/confirmation", json=context).status_code == 200
        assert [target["id"] for target in client.get("/reminders/action-targets").json()] == [
            action["id"]
        ]
        saved = client.put(reminder, json=payload)
        assert saved.status_code == 200, saved.text
        assert client.put(reminder, json=payload).json() == saved.json()
        assert client.get(path).json()["revision"] == action["revision"]
        assert (
            client.put(
                reminder, json=payload | {"rule": payload["rule"] | {"time": "01:00"}}
            ).status_code
            == 409
        )

        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        now += timedelta(minutes=1)
        state.reminder_scheduler.tick()
        state.reminder_scheduler.tick()
        [item] = client.get("/reminders").json()["reminders"]
        assert item["kind"] == kind
        card = item["card"]
        assert card["local_date"] == "2026-12-10"
        tap = f"/reminders/{kind}/{action['id']}/{card['id']}/open"
        assert client.post(tap).json() == item

        attempt_path = f"{path}/{kind}-attempts/{uuid4()}"
        outcome = {
            "action_revision": action["revision"],
            "expected_revision": 0,
            "status": "draft",
            "relevant_date": card["local_date"],
        }
        if kind == "activity":
            outcome["selection"] = {
                "origin": "agreed",
                "source_ids": action["source_ids"],
                "label": action_settings["agreed_activity"],
            }
        first = client.put(attempt_path, json=outcome)
        assert first.status_code == 200, first.text
        assert client.post(tap).status_code == 200
        done = client.put(
            attempt_path,
            json=outcome
            | {
                "expected_revision": first.json()["revision"],
                "status": "confirmed",
                "outcome": "completed",
            },
        )
        assert done.status_code == 200, done.text
        assert client.get("/reminders").json()["reminders"] == []
        assert client.post(tap).status_code == 410

    with TestClient(create_app(settings, transcription_client=FakeOpenAIClient())) as client:
        state = client.app.state
        state.recurring_reminder_service.now = lambda: now
        assert (
            client.put("/reminders/preferences/actions", json={"enabled": False}).status_code == 200
        )
        now += timedelta(days=interval)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        assert (
            client.put("/reminders/preferences/actions", json={"enabled": True}).status_code == 200
        )
        state.reminder_scheduler.tick()
        [next_item] = client.get("/reminders").json()["reminders"]
        next_card = next_item["card"]
        assert next_card["id"] != card["id"]
        assert next_card["local_date"] != card["local_date"]
        next_tap = f"/reminders/{kind}/{action['id']}/{next_card['id']}/open"
        assert client.post(next_tap).status_code == 200

        moved = client.put(
            reminder,
            json={
                "expected_revision": saved.json()["revision"],
                "rule": payload["rule"] | {"time": "01:00"},
            },
        )
        assert moved.status_code == 200, moved.text
        assert client.post(next_tap).status_code == 410
        now += timedelta(hours=1)
        state.reminder_scheduler.tick()
        assert client.post(next_tap).status_code == 200
        assert client.delete(path).status_code == 204
        assert client.post(next_tap).status_code == 410
