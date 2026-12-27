from concurrent.futures import ThreadPoolExecutor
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


def test_a_guarded_appointment_never_replaces_one_the_person_was_not_shown(recordings_dir):
    path = "/reminders/session/appointment"
    first, second, third = (
        {"date": day, "time": "16:00", "time_zone": "America/New_York"}
        for day in ("2027-01-03", "2027-01-04", "2027-01-05")
    )
    with TestClient(create_app(Settings(recordings_dir=recordings_dir))) as client:

        def saved():
            return client.get("/reminders/session/settings").json()

        def put(appointment, **guard):
            return client.put(path, json=appointment | guard)

        # Null means that nothing was there, which is not the same as leaving it out.
        assert put(first, expected=None).json()["appointment"] == first
        before = saved()
        for expected in (None, second, first | {"time": "15:00"}, first | {"time_zone": "UTC"}):
            refused = put(third, expected=expected)
            assert refused.status_code == 409 and "changed" in refused.json()["detail"]
        assert saved() == before
        assert put(second, expected=first).json()["appointment"] == second
        # Sending the same save again after a lost reply is not a conflict.
        assert put(second, expected=first).status_code == 200
        # Journey's own editor sends no expectation and works as before.
        assert put(third).json()["appointment"] == third
        assert put(first, expected={"date": "2027-01-05"}).status_code == 422
        assert set(saved()["appointment"]) == {"date", "time", "time_zone"}


def test_only_one_of_several_simultaneous_guarded_saves_wins(recordings_dir):
    shown = {"date": "2027-01-03", "time": "16:00", "time_zone": "UTC"}
    with TestClient(create_app(Settings(recordings_dir=recordings_dir))) as client:
        path = "/reminders/session/appointment"
        assert client.put(path, json=shown).status_code == 200
        wanted = [shown | {"time": f"{hour:02}:00"} for hour in range(8, 16)]
        with ThreadPoolExecutor(len(wanted)) as pool:
            replies = list(
                pool.map(lambda item: client.put(path, json=item | {"expected": shown}), wanted)
            )
        assert sorted(reply.status_code for reply in replies) == [200] + [409] * 7
        [winner] = [item for item, reply in zip(wanted, replies, strict=True) if reply.is_success]
        settings = client.get("/reminders/session/settings").json()
        assert settings["appointment"] == winner
