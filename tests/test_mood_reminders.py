import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.mood_preparation import MoodOpening
from app.schemas.mood_reminders import MoodReminderDecision
from app.services import actions as actions_module
from app.services.mood_reminders import scheduled_instant
from tests.test_actions import generate_candidate
from tests.test_mood_preparation import MoodClient
from tests.test_mood_setup import setup_request
from tests.test_session_insights_review import review_payload

HEADERS = {"Authorization": "Bearer test-reminder-token"}


class ReminderClient(MoodClient):
    def __init__(self):
        super().__init__()
        self.reminder_calls = []
        self.reminder_started = Event()
        self.release_reminder = None
        self.mode = "send"
        original = self.responses.parse

        def parse(**kwargs):
            if kwargs["text_format"] is not MoodReminderDecision:
                return original(**kwargs)
            context = json.loads(kwargs["input"][1]["content"])
            self.reminder_calls.append((kwargs["model"], context))
            self.reminder_started.set()
            if self.release_reminder:
                assert self.release_reminder.wait(5)
            if self.mode == "failure":
                raise TimeoutError("PRIVATE REMINDER PROVIDER ERROR")
            if self.mode == "skip":
                decision = MoodReminderDecision(
                    decision="skip", card_text=None, source_ids=[], opening=None
                )
            else:
                sources = context["sources"]
                source = next(
                    (item for item in sources if item["kind"] == "reviewed_insight"), sources[0]
                )
                opening = (
                    None
                    if context["opening_already_saved"]
                    else MoodOpening(
                        introduction="You tried stepping outside after work. How did that feel?",
                        reflection_prompt=None,
                        source_ids=[source["id"]],
                    )
                )
                decision = MoodReminderDecision(
                    decision="send",
                    card_text="Take a moment to notice how today went.",
                    source_ids=[source["id"]],
                    opening=opening,
                )
            return SimpleNamespace(output_parsed=decision, _request_id="reminder-test")

        self.responses.parse = parse


@pytest.fixture
def demo(recordings_dir, monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 11, 30, 18, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz or UTC)

    monkeypatch.setattr(actions_module, "datetime", Clock)
    fake = ReminderClient()
    settings = Settings(
        recordings_dir=recordings_dir,
        openai_api_key="mock",
        mood_reminders_enabled=True,
        mood_reminder_test_token="test-reminder-token",
    )
    with TestClient(create_app(settings, transcription_client=fake)) as client:
        service = client.app.state.mood_reminder_service
        service.now = Clock.now
        yield client, service, fake, Clock


def setup_action(client, *, enable=True, cadence="daily", weekday=None):
    recording, _ = generate_candidate(client)
    insights = client.post(
        f"/recordings/{recording['id']}/insights", json={"session_date": "2026-11-29"}
    ).json()
    review = client.put(
        f"/recordings/{recording['id']}/insights/review",
        json=review_payload(
            insights, disposition="edited", displayed_text="You tried a walk after work."
        ),
    )
    assert review.status_code == 200
    payload = setup_request(insights, ["mood"])
    payload["settings"].update(
        duration_kind="ongoing",
        cadence=cadence,
        weekly_weekday=weekday,
        preferred_check_in_time="20:00",
        preferred_time_zone="Europe/Belgrade",
    )
    response = client.put(
        f"/recordings/{recording['id']}/action-candidates/C1/review", json=payload
    )
    assert response.status_code == 200, response.text
    action = response.json()["action"]
    assert not action["reminders_enabled"]
    if enable:
        preference = client.put(f"/actions/{action['id']}/reminders", json={"enabled": True})
        assert preference.status_code == 200 and preference.json()["reminders_enabled"]
    return action


def run_endpoint(action):
    return f"/internal/reminders/mood/{action['id']}/run"


def confirm(client, action, entry):
    values = entry["values"] | {
        "mood_value": 5,
        "scale_id": action["settings"]["configuration"]["scale"]["id"],
    }
    response = client.post(
        f"/actions/{action['id']}/entries/{entry['id']}/confirm",
        json={
            "values": values,
            "expected_revision": entry["revision"],
            "idempotency_key": str(entry["id"]),
        },
    )
    assert response.status_code == 200, response.text


def test_scheduled_context_and_opening_are_saved_once_and_expire(demo):
    client, service, fake, clock = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    service.tick()
    assert not fake.reminder_calls
    clock.instant += timedelta(minutes=30)
    service.tick()
    feed = client.get("/reminders/mood")
    assert feed.headers["cache-control"] == "no-store"
    [reminder] = feed.json()["reminders"]
    assert reminder["local_date"] == "2026-11-30"
    assert reminder["text"] == "Take a moment to notice how {{date:2026-11-30}} went."
    assert client.get(f"/actions/{action_id}/entries").json() == {"entries": []}

    open_path = f"/reminders/mood/{action_id}/{reminder['id']}/open"
    clock.instant += timedelta(minutes=5)
    result = client.post(open_path)
    assert result.status_code == 200
    entry = result.json()
    assert entry["id"] == reminder["entry_id"]
    assert entry["values"]["entry_time"] == "2026-11-30T20:05:00+01:00"
    assert entry["ai_preparation"]["opening"]["introduction"].startswith(
        "You tried stepping outside"
    )
    assert not entry["prepared_only"]
    reopened = client.post(f"/actions/{action_id}/entries/today", json={"time_zone": "UTC"})
    assert reopened.json() == entry == client.post(open_path).json()
    assert (
        client.post(run_endpoint(action), headers=HEADERS).json()["reminder_id"] == reminder["id"]
    )
    [(model, context)] = fake.reminder_calls
    assert model == "gpt-6-luna"
    assert any(item["kind"] == "reviewed_insight" for item in context["sources"])
    assert not fake.opening_calls

    clock.instant += timedelta(hours=6)
    assert client.get("/reminders/mood").json()["reminders"] == []
    assert client.post(open_path).status_code == 410
    second = client.post(run_endpoint(action), headers=HEADERS).json()
    assert second["status"] == "ready"
    assert second["reminder_id"] != reminder["id"]


def test_private_test_trigger_and_completion(demo):
    client, service, fake, _ = demo
    action = setup_action(client, enable=False)
    assert client.post(run_endpoint(action)).status_code == 404
    assert (
        client.post(run_endpoint(action), headers={"Authorization": "Bearer wrong"}).status_code
        == 404
    )
    assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "ineligible"
    assert not fake.reminder_calls
    assert service.actions.set_mood_reminders(UUID(action["id"]), True).reminders_enabled
    now = client.post(run_endpoint(action), headers=HEADERS).json()
    assert now["status"] == "ready"
    path = f"/reminders/mood/{action['id']}/{now['reminder_id']}/open"
    entry = client.post(path).json()
    confirm(client, action, entry)
    assert client.post(path).status_code == 410
    assert client.get("/reminders/mood").json()["reminders"] == []
    assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "skipped"
    assert len(fake.reminder_calls) == 1


@pytest.mark.parametrize(("mode", "attempts"), [("skip", 1), ("failure", 2)])
def test_skip_and_bounded_failure_leave_manual_check_in_available(demo, mode, attempts):
    client, _, fake, _ = demo
    action = setup_action(client)
    fake.mode = mode
    path = run_endpoint(action)
    response = client.post(path, headers=HEADERS)
    assert response.json() == client.post(path, headers=HEADERS).json()
    assert response.json()["status"] == "skipped"
    assert "PRIVATE" not in response.text and len(fake.reminder_calls) == attempts
    assert client.get("/reminders/mood").json()["reminders"] == []

    entry = client.post(
        f"/actions/{action['id']}/entries/today", json={"time_zone": "UTC", "adaptive": True}
    ).json()
    assert entry["ai_preparation"] is None
    prepared = client.post(f"/actions/{action['id']}/entries/{entry['id']}/prepare", json={}).json()
    assert prepared["ai_preparation"]["status"] == "ready"


def test_reminder_for_existing_manual_opening_keeps_it(demo):
    client, _, fake, _ = demo
    action = setup_action(client)
    base = f"/actions/{action['id']}/entries"
    entry = client.post(f"{base}/today", json={"time_zone": "UTC", "adaptive": True}).json()
    prepared = client.post(f"{base}/{entry['id']}/prepare", json={}).json()
    response = client.post(run_endpoint(action), headers=HEADERS).json()
    assert response["status"] == "ready"
    assert fake.reminder_calls[0][1]["opening_already_saved"]
    path = f"/reminders/mood/{action['id']}/{response['reminder_id']}/open"
    assert client.post(path).json() == prepared
    client.put(f"/actions/{action['id']}/reminders", json={"enabled": False})
    assert client.post(path).status_code == 410


def test_confirmation_during_generation_does_not_publish(demo):
    client, _, fake, _ = demo
    action = setup_action(client)
    fake.release_reminder = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(client.post, run_endpoint(action), headers=HEADERS)
        try:
            assert fake.reminder_started.wait(5)
            base = f"/actions/{action['id']}/entries"
            entry = client.post(f"{base}/today", json={"time_zone": "UTC", "adaptive": True}).json()
            assert (
                client.post(f"{base}/{entry['id']}/prepare", json={}).json()["ai_preparation"][
                    "status"
                ]
                == "pending"
            )
            assert not fake.opening_calls
            confirm(client, action, entry)
        finally:
            fake.release_reminder.set()
        assert run.result(timeout=5).json()["status"] == "skipped"
    assert not client.get("/reminders/mood").json()["reminders"]


def test_cadence_and_daylight_saving(demo):
    client, service, fake, clock = demo
    action = setup_action(client, cadence="weekly", weekday=1)
    assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "ineligible"
    clock.instant += timedelta(days=1, minutes=30)
    assert service.run(UUID(action["id"])).status == "ready"
    assert len(fake.reminder_calls) == 1
    zone = ZoneInfo("Europe/Belgrade")
    assert scheduled_instant(date(2026, 3, 29), "02:30", zone) == datetime(
        2026, 3, 29, 1, tzinfo=UTC
    )
    assert scheduled_instant(date(2026, 10, 25), "02:30", zone) == datetime(
        2026, 10, 25, 0, 30, tzinfo=UTC
    )
    assert client.post(f"/reminders/mood/{action['id']}/{uuid4()}/open").status_code == 410
