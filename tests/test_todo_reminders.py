import json
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.services.expo_push import ExpoPush
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.test_mood_setup import setup_request
from tests.test_session_insights import upload_recording
from tests.test_todo_actions import review_context, todo_client


def test_confirmed_todo_reminder_uses_shared_scheduler_and_workspace_preferences(recordings_dir):
    settings = Settings(
        recordings_dir=recordings_dir,
        openai_api_key="mock",
        mood_reminders_enabled=True,
        ios_push_enabled=True,
    )
    now = datetime(2026, 12, 10, 16, tzinfo=UTC)
    token = "ExpoPushToken[fictional-token]"
    device_path = f"/reminders/push/devices/{uuid4()}"
    pushes = []

    def provider(request):
        pushes.append(json.loads(request.content))
        return httpx.Response(200, json={"data": {"status": "ok", "id": "todo-ticket"}})

    with TestClient(create_app_with_mocked_transcription(settings, todo_client())) as client:
        state = client.app.state
        state.todo_reminder_service.now = lambda: now
        state.push_reminders.now = lambda: now
        state.push_reminders.provider = ExpoPush(None, transport=httpx.MockTransport(provider))
        assert client.put(device_path, json={"token": token}).status_code == 204
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        assert client.post(f"{base}/transcription").status_code == 200
        draft = client.post(
            f"{base}/insights?include_todos=true", json={"session_date": "2026-12-09"}
        ).json()
        review = f"{base}/action-candidates"
        assert (
            client.put(f"{review}/C1/review", json=setup_request(draft, ["mood"])).status_code
            == 200
        )
        context = review_context(draft)
        added = client.put(
            f"{review}/C2/review",
            json={
                **context,
                "disposition": "activate",
                "settings": {
                    "title": "Book a work check-in",
                    "exact_task": "Schedule a meeting",
                    "due_date": "2026-12-11",
                },
            },
        )
        assert added.status_code == 200, added.text
        action = added.json()["action"]
        path = f"/actions/{action['id']}"
        rule_path = f"{path}/todo-reminder"
        payload = {
            "expected_revision": action["revision"],
            "rule": {"date": "2026-12-10", "time": "18:00", "time_zone": "Europe/Belgrade"},
        }
        assert client.get(rule_path).json()["confirmed"] is False
        assert client.get("/reminders/todos").json() == []
        assert client.put(rule_path, json=payload).status_code == 409
        assert (
            client.put(
                f"{review}/C3/review", json={**context, "disposition": "reject", "settings": None}
            ).status_code
            == 200
        )
        assert (
            client.put(f"{base}/actions/confirmation?include_todos=true", json=context).status_code
            == 200
        )

        targets = client.get("/reminders/todos")
        assert targets.headers["cache-control"] == "no-store"
        assert [item["id"] for item in targets.json()] == [action["id"]]

        invalid = payload | {"rule": payload["rule"] | {"time_zone": "Invalid/Zone"}}
        assert client.put(rule_path, json=invalid).status_code == 422
        saved = client.put(rule_path, json=payload)
        assert saved.status_code == 200, saved.text
        assert client.put(rule_path, json=payload).json() == saved.json()
        first = saved.json()["reminder"]
        tap = f"/reminders/todo/{action['id']}/{first['id']}/open"
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        assert pushes == []

        now += timedelta(hours=1)
        state.reminder_scheduler.tick()
        state.reminder_scheduler.tick()
        [item] = client.get("/reminders").json()["reminders"]
        assert item["kind"] == "todo" and item["card"]["id"] == first["id"]
        assert item["card"]["text"] == item["card"]["title"] == "Book a work check-in"
        assert pushes == [
            {
                "to": token,
                "title": "Moodi",
                "body": "You have a reminder in Moodi.",
                "data": {"reminderId": first["id"]},
                "expiration": int(datetime.fromisoformat(item["card"]["expires_at"]).timestamp()),
            }
        ]
        stored = state.action_service.load_todo(UUID(action["id"]))
        legacy_card = state.todo_reminder_service.card(
            stored.model_copy(update={"title": None}), now
        )
        assert legacy_card.title is None and legacy_card.text == "Schedule a meeting"
        opened = client.post(tap).json()["action"]
        assert opened["settings"]["due_date"] == "2026-12-11"
        assert opened["completed_at"] is None
        assert client.put("/reminders/preferences/actions", json={"enabled": False}).json() == {
            "sessions": True,
            "check_ins": True,
            "actions": False,
        }
        assert client.get("/reminders").json()["reminders"] == []
        assert client.post(tap).status_code == 410
        assert client.get(rule_path).json()["reminder"]["state"] == "enabled"
        assert client.delete(device_path).status_code == 204

    with TestClient(create_app_with_mocked_transcription(settings, todo_client())) as client:
        state = client.app.state
        state.todo_reminder_service.now = lambda: now
        assert client.get("/reminders/preferences").json()["actions"] is False
        client.put("/reminders/preferences/actions", json={"enabled": True})
        assert client.post(tap).status_code == 200

        # Moving the reminder replaces the occurrence while leaving the due date alone.
        moved = client.put(
            rule_path,
            json={
                "expected_revision": client.get(rule_path).json()["revision"],
                "rule": payload["rule"] | {"time": "19:00"},
            },
        ).json()
        next_id = moved["reminder"]["id"]
        assert next_id != first["id"] and client.post(tap).status_code == 410
        upcoming_tap = f"/reminders/todo/{action['id']}/{next_id}/open"
        paused = client.put(
            rule_path,
            json={
                "expected_revision": moved["revision"],
                "rule": payload["rule"] | {"time": "19:00", "state": "paused"},
            },
        ).json()
        now += timedelta(minutes=55)
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"] == []
        assert (
            client.put(
                rule_path,
                json={
                    "expected_revision": paused["revision"],
                    "rule": payload["rule"] | {"time": "19:00"},
                },
            ).status_code
            == 200
        )
        now += timedelta(minutes=5)
        state.reminder_scheduler.tick()
        assert client.post(upcoming_tap).status_code == 200
        assert client.put(f"{path}/completion").status_code == 200
        assert client.post(upcoming_tap).status_code == 410
        assert client.get("/reminders").json()["reminders"] == []
        assert client.get("/reminders/todos").json() == []
