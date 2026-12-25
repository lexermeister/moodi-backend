import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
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
        off = {"available": True, "registered": False, "details": False}
        assert client.get(path).json() == off
        assert client.put(path, json={"token": "bad"}).status_code == 422
        assert client.put(path, json={"token": TOKEN}).status_code == 204
        assert client.get(path).json() == {**off, "registered": True}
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
        assert client.get(path).json() == off
        assert client.put(path + "/refresh", json={"token": TOKEN}).status_code == 204
        assert not client.get(path).json()["registered"]


def test_private_wording_stays_out_of_detailed_notifications(tmp_path):
    now = datetime(2027, 1, 2, 15, tzinfo=UTC)
    sent = []

    def provider(request):
        payload = json.loads(request.content)
        sent.append((payload["title"], payload["body"]))
        return httpx.Response(200, json={"data": {"status": "ok", "id": "ticket"}})

    def card(**values):
        return SimpleNamespace(
            id=uuid4(), published_at=now, expires_at=now + timedelta(hours=1), **values
        )

    check_in = card(
        text="After a low day, how are things?", local_date=date(2027, 1, 2), time_zone="UTC"
    )
    todo = card(title=None, text="A long agreement.", context="Why.")
    activity = card(text="Walk before my medication", context="Why.")
    pushes = PushReminders(
        tmp_path / "push.sqlite3",
        "workspace",
        ExpoPush(None, transport=httpx.MockTransport(provider)),
        SimpleNamespace(feed=lambda: SimpleNamespace(reminders=[check_in])),
        SimpleNamespace(feed=lambda: [todo]),
        SimpleNamespace(feed=lambda: [("activity", activity)]),
        SimpleNamespace(card=lambda: None),
        enabled=True,
        now=lambda: now,
    )
    installation = uuid4()
    pushes.register(installation, TOKEN)
    pushes.set_details(installation, True)
    pushes.tick()
    general = ("Moodi", "You have a reminder in Moodi.")
    assert sent == [
        # Mood check-in text is written for inside Moodi and can mention how someone has been.
        ("Time for your check-in", "Take a moment to reflect on how your day has been."),
        # An older To-do has no short name, and the activity names a medical detail.
        general,
        general,
    ]


def push_service(database, sent, owner="workspace"):
    """One mood check-in is always ready, so every tick for a new device sends one push."""
    now = datetime(2027, 1, 2, 15, tzinfo=UTC)
    check_in = SimpleNamespace(
        id=uuid4(), published_at=now, local_date=date(2027, 1, 2), time_zone="UTC"
    )

    def provider(request):
        sent.append(json.loads(request.content)["title"])
        return httpx.Response(200, json={"data": {"status": "ok", "id": "ticket"}})

    empty = SimpleNamespace(feed=lambda: [], card=lambda: None)
    return PushReminders(
        database,
        owner,
        ExpoPush(None, transport=httpx.MockTransport(provider)),
        SimpleNamespace(feed=lambda: SimpleNamespace(reminders=[check_in])),
        empty,
        empty,
        empty,
        enabled=True,
        now=lambda: now,
    )


def test_details_belong_to_one_iphone_and_start_off(tmp_path):
    pushes = push_service(tmp_path / "push.sqlite3", [])
    phone, other = uuid4(), uuid4()
    pushes.set_details(phone, True)
    assert not pushes.shows_details(phone)  # An iPhone without notifications has no setting.
    pushes.register(phone, TOKEN)
    pushes.register(other, "ExpoPushToken[other-token]")
    assert not pushes.shows_details(phone)
    pushes.set_details(phone, True)
    assert pushes.shows_details(phone) and not pushes.shows_details(other)
    pushes.register(phone, "ExpoPushToken[rotated-token]", renew_only=True)
    assert pushes.shows_details(phone)
    pushes.unregister(phone)
    pushes.register(phone, TOKEN)
    assert not pushes.shows_details(phone)


def test_another_workspace_on_the_same_iphone_starts_discreet(tmp_path):
    first = push_service(tmp_path / "push.sqlite3", [])
    second = push_service(tmp_path / "push.sqlite3", [], owner="another-workspace")
    phone = uuid4()
    first.register(phone, TOKEN)
    first.set_details(phone, True)
    second.set_details(phone, False)
    assert first.shows_details(phone) and not second.shows_details(phone)
    second.register(phone, TOKEN)
    assert not first.shows_details(phone) and not second.shows_details(phone)


def test_a_registration_saved_before_this_setting_stays_discreet_until_changed(tmp_path):
    database, sent, phone = tmp_path / "push.sqlite3", [], uuid4()
    push_service(database, sent).register(phone, TOKEN)
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("ALTER TABLE devices DROP COLUMN details")
    pushes = push_service(database, sent)
    assert pushes.registered(phone) and not pushes.shows_details(phone)
    pushes.tick()
    assert sent == ["Moodi"]
    pushes.set_details(phone, True)
    assert pushes.shows_details(phone)
    push_service(database, sent).tick()
    assert sent == ["Moodi", "Time for your check-in"]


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

    def send(token):
        return push.send(token, uuid4(), 0, title="Moodi", body="You have a reminder in Moodi.")

    assert send("throttled").status == "retry"
    assert send("timeout").status == "unknown"
    assert send("server error").status == "unknown"
