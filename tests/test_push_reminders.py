import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services.expo_push import ExpoPush
from app.services.push_reminders import PushReminders

TOKEN = "ExpoPushToken[fictional-token]"


def test_shared_scheduler_delivers_a_session_once_and_cleans_up_invalid_tokens(recordings_dir):
    settings = Settings(
        recordings_dir=recordings_dir, ios_push_enabled=True, mood_reminders_enabled=True
    )
    now = datetime(2027, 1, 2, 14, 59, tzinfo=UTC)
    installation = uuid4()
    path = f"/reminders/push/devices/{installation}"
    calls = []

    def provider(request):
        payload = json.loads(request.content)
        calls.append((request.url.path, payload))
        if request.url.path.endswith("/send"):
            return httpx.Response(200, json={"data": {"status": "ok", "id": "ticket-1"}})
        return httpx.Response(
            200,
            json={
                "data": {
                    "ticket-1": {"status": "error", "details": {"error": "DeviceNotRegistered"}}
                }
            },
        )

    with TestClient(create_app(settings)) as client:
        state = client.app.state
        state.session_reminder_service.now = lambda: now
        state.push_reminders.now = lambda: now
        state.push_reminders.provider = ExpoPush(None, transport=httpx.MockTransport(provider))
        assert client.get(path).json() == {"available": True, "registered": False}
        assert client.put(path, json={"token": "bad"}).status_code == 422
        assert client.put(path, json={"token": TOKEN}).status_code == 204
        assert client.get(path).json() == {"available": True, "registered": True}
        assert (
            client.put(
                "/reminders/session/appointment",
                json={
                    "date": "2027-01-03",
                    "time": "15:00",
                    "time_zone": "UTC",
                },
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/reminders/session/settings",
                json={
                    "enabled": True,
                    "lead_hours": 24,
                },
            ).status_code
            == 200
        )

        state.reminder_scheduler.tick()
        assert calls == []
        now += timedelta(minutes=1)
        state.reminder_scheduler.tick()
        card = client.get("/reminders").json()["session"]
        assert calls == [
            (
                "/--/api/v2/push/send",
                {
                    "to": TOKEN,
                    "title": "Moodi",
                    "body": "You have a reminder in Moodi.",
                    "data": {"reminderId": card["id"]},
                    "expiration": int((now + timedelta(days=1)).timestamp()),
                },
            )
        ]
        state.reminder_scheduler.tick()
        assert len(calls) == 1

    with TestClient(create_app(settings)) as client:
        state = client.app.state
        state.session_reminder_service.now = lambda: now
        state.push_reminders.now = lambda: now
        state.push_reminders.provider = ExpoPush(None, transport=httpx.MockTransport(provider))
        state.reminder_scheduler.tick()
        assert len(calls) == 1
        now += timedelta(minutes=15)
        state.reminder_scheduler.tick()
        assert calls[-1] == ("/--/api/v2/push/getReceipts", {"ids": ["ticket-1"]})
        assert client.get(path).json() == {"available": True, "registered": False}
        assert client.put(path + "/refresh", json={"token": TOKEN}).status_code == 204
        assert not client.get(path).json()["registered"]


def test_registration_scoped_to_one_owner_and_refresh_cannot_undo_logout(recordings_dir):
    settings = Settings(
        recordings_dir=recordings_dir, ios_push_enabled=True, mood_reminders_enabled=True
    )
    with TestClient(create_app(settings)) as client:
        state = client.app.state
        first = state.push_reminders
        second = PushReminders(
            first.database,
            "different-workspace",
            first.provider,
            first.check_ins,
            first.todos,
            first.recurring,
            first.sessions,
            enabled=True,
        )
        installation = uuid4()
        first.register(installation, TOKEN)
        assert first.registered(installation)
        assert not second.registered(installation)
        second.unregister(installation)
        assert first.registered(installation)
        second.register(installation, TOKEN, renew_only=True)
        assert not second.registered(installation)
        second.register(installation, TOKEN)
        assert second.registered(installation)
        assert not first.registered(installation)
        first.unregister(installation)
        assert second.registered(installation)
        second.unregister(installation)
        second.register(installation, TOKEN, renew_only=True)
        assert not second.registered(installation)


def test_expo_transport_distinguishes_throttles_from_ambiguous_failures():
    def provider(request):
        token = json.loads(request.content)["to"]
        if token == "timeout":
            raise httpx.ReadTimeout("provider timeout")
        return httpx.Response(429 if token == "throttled" else 503)

    push = ExpoPush(None, transport=httpx.MockTransport(provider))
    assert push.send("throttled", uuid4(), 0).status == "retry"
    assert push.send("timeout", uuid4(), 0).status == "unknown"
    assert push.send("server error", uuid4(), 0).status == "unknown"
