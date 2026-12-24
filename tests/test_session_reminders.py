from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


def test_session_preparation_reminder_respects_reschedule_category_and_start(recordings_dir):
    settings = Settings(recordings_dir=recordings_dir, mood_reminders_enabled=True)
    now = datetime(2026, 12, 10, 7, 59, tzinfo=UTC)
    appointment = {"date": "2026-12-11", "time": "09:00", "time_zone": "Europe/Belgrade"}
    with TestClient(create_app(settings)) as client:
        state = client.app.state
        state.session_reminder_service.now = lambda: now
        rule = {"enabled": True, "lead_hours": 24}
        configured = client.put("/reminders/session/settings", json=rule)
        assert configured.status_code == 200
        assert configured.json()["enabled"] and configured.json()["appointment"] is None
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["session"] is None
        assert client.put("/reminders/session/appointment", json=appointment).status_code == 200
        assert client.put("/reminders/session/settings", json=rule).status_code == 200
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["session"] is None
        now += timedelta(minutes=1)
        state.reminder_scheduler.tick()
        first = client.get("/reminders").json()["session"]
        tap = f"/reminders/session/{first['id']}/open"
        assert client.post(tap).json() == first
        client.put("/reminders/preferences/sessions", json={"enabled": False})
        assert client.post(tap).status_code == 410
        client.put("/reminders/preferences/sessions", json={"enabled": True})
        assert (
            client.put(
                "/reminders/session/appointment", json=appointment | {"time": "10:00"}
            ).status_code
            == 200
        )
        assert client.post(tap).status_code == 410
        now += timedelta(hours=1)
        state.reminder_scheduler.tick()
    with TestClient(create_app(settings)) as client:
        client.app.state.session_reminder_service.now = lambda: now
        second = client.get("/reminders").json()["session"]
        assert second["id"] != first["id"]
        second_tap = f"/reminders/session/{second['id']}/open"
        now += timedelta(hours=23)
        assert client.post(second_tap).status_code == 200
        now += timedelta(hours=1)
        assert client.post(second_tap).status_code == 410
