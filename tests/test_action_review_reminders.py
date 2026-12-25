from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.session_insights import TodoCandidate
from app.services.actions import ActionStorageError
from tests.test_activity_actions import candidate as activity_candidate
from tests.test_practice_actions import candidate as practice_candidate
from tests.test_session_insights import FakeOpenAIClient, upload_recording


def review_fixture(client, kind):
    day = datetime.now(UTC).date() + timedelta(days=10)
    rule = {"time": "17:00", "time_zone": "Europe/Belgrade", "state": "enabled"}
    if kind == "todo":
        item = TodoCandidate(
            id="C1",
            type="todo",
            state="review_ready",
            actor="client",
            title="Send the form",
            exact_task="Send the form",
            timing=None,
            source_excerpt="I'll send the form",
            source_ids=["S1"],
        )
        rule["date"] = day.isoformat()
        settings = {"due_date": (day + timedelta(days=1)).isoformat()}
    elif kind == "activity":
        item = activity_candidate("specific")
        rule.update(cadence="daily", weekly_weekday=None)
        settings = {"assignment_kind": "specific", "agreed_activity": item.agreed_activity}
    else:
        item = practice_candidate()
        rule.update(cadence="weekly", weekly_weekday=day.weekday())
        settings = {"technique": item.technique}
    settings["exact_task"] = item.exact_task
    recording = upload_recording(client)
    base = f"/recordings/{recording['id']}"
    context = {"draft_id": "draft", "source_version": "source"}
    client.app.state.action_service.insights_service = SimpleNamespace(
        load_completed=lambda _: SimpleNamespace(
            **context, result=SimpleNamespace(action_candidates=[item])
        )
    )
    review = f"{base}/action-candidates/{item.id}"
    confirmation = f"{base}/actions/confirmation?include_todos=true"
    return (
        review,
        confirmation,
        context,
        {
            **context,
            "disposition": "activate",
            "settings": settings,
            "reminder": rule,
        },
        day,
    )


def use_clock(state, now):
    state.recurring_reminder_service.now = now
    state.todo_reminder_service.now = now


@pytest.mark.parametrize("kind", ["todo", "activity", "practice"])
def test_review_rule_flows_to_settings_and_feed(recordings_dir, kind):
    config = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        state = client.app.state
        review, confirmation, context, payload, day = review_fixture(client, kind)
        now = datetime.combine(day, time(16), tzinfo=ZoneInfo("Europe/Belgrade")).astimezone(UTC)
        use_clock(state, lambda: now)
        if kind == "todo":
            invalid = payload | {"reminder": payload["reminder"] | {"date": "2000-01-01"}}
            assert client.put(f"{review}/review", json=invalid).status_code == 409
            assert client.get(f"{review}/resolution").json()["status"] == "needs_setup"

        added = client.put(f"{review}/review", json=payload)
        assert added.status_code == 200, added.text
        action = added.json()["action"]
        path = f"/actions/{action['id']}"
        reminder_path = f"{path}/{'todo' if kind == 'todo' else 'recurring'}-reminder"
        assert client.put(f"{review}/review", json=payload).json() == added.json()
        initial = client.get(reminder_path).json()
        assert initial["confirmed"] is False
        assert initial["reminder"]["time"] == "17:00"
        now += timedelta(hours=1)
        state.reminder_scheduler.tick()
        assert client.get("/reminders/action-targets").json() == []
        assert client.get("/reminders").json()["reminders"] == []
        confirmed = client.put(confirmation, json=context)
        assert confirmed.json()["action_ids"] == [action["id"]]

        target = client.get("/reminders/action-targets").json()
        assert [item["id"] for item in target] == [action["id"]]
        rule = payload["reminder"] | {"time": "18:00"}
        edit = client.put(
            reminder_path, json={"rule": rule, "expected_revision": initial["revision"]}
        )
        assert edit.status_code == 200, edit.text
        assert client.put(f"{review}/review", json=payload).status_code == 409
        assert client.get(reminder_path).json()["reminder"]["time"] == "18:00"
        assert client.get(path).json()["settings"] == action["settings"]
        client.put("/reminders/preferences/actions", json={"enabled": False}).raise_for_status()

    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        state = client.app.state
        use_clock(state, lambda: now)
        assert client.get(reminder_path).json()["reminder"]["time"] == "18:00"
        now += timedelta(hours=1)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        client.put("/reminders/preferences/actions", json={"enabled": True}).raise_for_status()
        state.reminder_scheduler.tick()
        state.reminder_scheduler.tick()
        [delivered] = client.get("/reminders").json()["reminders"]
        assert delivered["kind"] == kind and delivered["card"]["action_id"] == action["id"]
        revision = client.get(reminder_path).json()["revision"]
        disabled = client.put(
            reminder_path,
            json={"rule": rule | {"state": "disabled"}, "expected_revision": revision},
        )
        assert disabled.status_code == 200, disabled.text
        assert client.get("/reminders").json()["reminders"] == []
        if kind == "todo":
            client.put(f"{path}/completion").raise_for_status()
        else:
            client.delete(path).raise_for_status()
        assert client.get("/reminders/action-targets").json() == []


@pytest.mark.parametrize(
    ("kind", "decision"),
    [("todo", "retry"), ("activity", "skip"), ("practice", "without_reminder")],
)
def test_review_recovers_if_commit_fails(recordings_dir, monkeypatch, kind, decision):
    config = Settings(recordings_dir=recordings_dir, openai_api_key="mock")
    with TestClient(create_app(config, FakeOpenAIClient())) as client:
        review, confirmation, context, payload, _ = review_fixture(client, kind)
        service = client.app.state.action_service
        write = service._atomic_write
        invalid_skip = context | {"disposition": "reject", "reminder": payload["reminder"]}
        assert client.put(f"{review}/review", json=invalid_skip).status_code == 422

        def fail_review(path, data):
            if service.reviews_directory in path.parents:
                raise ActionStorageError("Fictional disk failure")
            write(path, data)

        with monkeypatch.context() as failing:
            failing.setattr(service, "_atomic_write", fail_review)
            failed = client.put(f"{review}/review", json=payload)
        assert failed.status_code == 502
        assert client.get(f"{review}/resolution").json()["status"] == "needs_setup"
        assert not client.put(confirmation, json=context).is_success

        if decision == "skip":
            payload = context | {"disposition": "reject"}
        elif decision == "without_reminder":
            del payload["reminder"]
        retry = client.put(f"{review}/review", json=payload)
        assert retry.is_success, retry.text
        confirmation = client.put(confirmation, json=context)
        assert confirmation.is_success, confirmation.text
        if decision == "skip":
            assert confirmation.json()["action_ids"] == []
            assert not list(service.actions_directory.glob("*.json"))
            assert not list(service.reminders_directory.rglob("*.json"))
        else:
            [action_id] = confirmation.json()["action_ids"]
            suffix = "todo" if kind == "todo" else "recurring"
            path = f"/actions/{action_id}/{suffix}-reminder"
            settings = client.get(path).json()
            assert settings["available"] is False
            if decision == "retry":
                rule = payload["reminder"] | {"time": "19:00"}
                assert settings["reminder"]["time"] == "17:00"
                updated = client.put(
                    path, json={"rule": rule, "expected_revision": settings["revision"]}
                )
                assert updated.is_success, updated.text
                assert updated.json()["reminder"]["time"] == "19:00"
                assert client.get("/reminders").json()["reminders"] == []
            else:
                assert settings["reminder"] is None
