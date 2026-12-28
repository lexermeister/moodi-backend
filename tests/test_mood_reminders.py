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
from app.schemas.mood_preparation import MoodOpening
from app.schemas.mood_reminders import (
    MoodReminderDecision,
    MoodReminderOccurrence,
    mood_reminder_id,
)
from app.services import actions as actions_module
from app.services.actions import ActionService, ActionStorageError
from app.services.mood_preparation import MoodPreparationService
from app.services.mood_reminders import MoodReminderService
from app.services.reminder_scheduler import scheduled_instant
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.test_actions import generate_candidate
from tests.test_mood_preparation import MoodClient, named_reason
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
            assert "10 minus the stored tension score" in kwargs["input"][0]["content"]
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
                    reason=opening and named_reason(context, source["id"]),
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
    with TestClient(create_app_with_mocked_transcription(settings, fake)) as client:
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


def occurrence_for(service, action, day=date(2026, 11, 30)):
    action_id = UUID(action["id"])
    return service.actions.load_mood_reminder(action_id, mood_reminder_id(action_id, day))


def restarted(service):
    actions = ActionService(service.actions.root.parent, service.actions.insights_service)
    previous = service.preparation
    preparation = MoodPreparationService(
        actions, previous.reviews, previous.activities, previous.practices, previous.generator
    )
    return MoodReminderService(actions, preparation, enabled=True, now=service.now)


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
    client.app.state.reminder_scheduler.tick()
    assert not fake.reminder_calls
    clock.instant += timedelta(minutes=30)
    client.app.state.reminder_scheduler.tick()
    feed = client.get("/reminders/mood")
    assert feed.headers["cache-control"] == "no-store"
    [reminder] = feed.json()["reminders"]
    occurrence = occurrence_for(service, action)
    assert isinstance(occurrence, MoodReminderOccurrence)
    assert occurrence.status == "ready" and occurrence.provider_attempts == 1
    assert occurrence.scheduled_at == datetime(2026, 11, 30, 19, tzinfo=UTC)
    assert occurrence.generation_deadline == datetime(2026, 11, 30, 19, 15, tzinfo=UTC)
    assert occurrence.expires_at == datetime(2026, 11, 30, 23, tzinfo=UTC)
    assert str(occurrence.entry_id) == reminder["entry_id"]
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
    client, service, fake, _ = demo
    action = setup_action(client)
    fake.mode = mode
    path = run_endpoint(action)
    response = client.post(path, headers=HEADERS)
    assert response.json() == client.post(path, headers=HEADERS).json()
    expected = "skipped" if mode == "skip" else "failed"
    reason = "luna_skip" if mode == "skip" else "timeout"
    assert response.json()["status"] == expected
    assert response.json()["reason"] == reason
    occurrence = occurrence_for(service, action)
    assert occurrence.status == expected and occurrence.reason == reason
    assert occurrence.provider_attempts == attempts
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
    client, service, fake, _ = demo
    action = setup_action(client)
    fake.release_reminder = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(client.post, run_endpoint(action), headers=HEADERS)
        try:
            assert fake.reminder_started.wait(5)
            assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "pending"
            pending = occurrence_for(service, action)
            assert pending.status == "pending" and pending.provider_attempts == 1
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
        assert run.result(timeout=5).json()["status"] == "cancelled"
    assert occurrence_for(service, action).reason == "completed"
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


def test_schedule_preview_update_revision_and_completion(demo):
    client, service, fake, clock = demo
    action = setup_action(client, enable=False)
    path = f"/actions/{action['id']}/schedule"
    preview = client.get(path).json()
    assert preview["next_reminder_state"] == "off"
    assert preview["reminder_service_available"]
    payload = {
        "cadence": "weekly",
        "weekly_weekday": 0,
        "preferred_check_in_time": "21:00",
        "preferred_time_zone": "Europe/Belgrade",
        "reminders_enabled": True,
        "expected_revision": action["revision"],
    }
    response = client.put(path, json=payload)
    assert response.status_code == 200, response.text
    updated = response.json()
    assert updated["action"]["revision"] == action["revision"] + 1
    assert updated["next_reminder_at"] == "2026-11-30T20:00:00Z"
    assert client.put(path, json=payload).json() == updated
    assert client.put(path, json=payload | {"preferred_check_in_time": "22:00"}).status_code == 409
    for invalid in (
        {"weekly_weekday": None},
        {"preferred_time_zone": "Invalid/Zone"},
        {"preferred_check_in_time": "25:00"},
    ):
        assert (
            client.put(
                path, json=payload | invalid | {"expected_revision": updated["action"]["revision"]}
            ).status_code
            == 422
        )
    assert client.get(path).json() == updated
    assert not fake.reminder_calls
    assert client.get(f"/actions/{action['id']}/entries").json()["entries"] == []
    clock.instant = datetime(2026, 11, 30, 20, 5, tzinfo=UTC)
    assert client.get(path).json()["next_reminder_state"] == "due"
    assert service.run(UUID(action["id"])).status == "ready"
    assert client.get(path).json()["next_reminder_at"] == "2026-12-07T20:00:00Z"
    preference = f"/actions/{action['id']}/reminders"
    turned_off = client.put(
        preference, json={"enabled": False, "expected_revision": updated["action"]["revision"]}
    ).json()
    assert turned_off["revision"] == updated["action"]["revision"] + 1
    assert turned_off["settings"] == updated["action"]["settings"]
    assert (
        client.put(
            preference, json={"enabled": True, "expected_revision": updated["action"]["revision"]}
        ).status_code
        == 409
    )
    assert client.get(path).json()["next_reminder_state"] == "off"


def test_schedule_legacy_edit_and_feature_disabled(demo):
    client, service, _, _ = demo
    recording, insights = generate_candidate(client)
    raw = client.put(
        f"/recordings/{recording['id']}/action-candidates/C1/review",
        json=setup_request(insights, ["mood"]),
    )
    assert raw.status_code == 200
    action = raw.json()["action"]
    path = f"/actions/{action['id']}/schedule"
    assert client.get(path).json()["next_reminder_state"] == "needs_schedule"
    service.enabled = False
    payload = {
        "cadence": "daily",
        "weekly_weekday": None,
        "preferred_check_in_time": "20:00",
        "preferred_time_zone": "Europe/Belgrade",
        "expected_revision": action["revision"],
    }
    assert client.put(path, json=payload | {"reminders_enabled": True}).status_code == 409
    assert client.get(path).json()["action"] == action
    saved = client.put(path, json=payload).json()
    assert saved["action"]["settings"]["duration_kind"] == "ongoing"
    assert saved["action"]["settings"]["start_date"] is None
    assert saved["action"]["id"] == action["id"]
    assert saved["next_reminder_state"] == "off"
    assert not saved["reminder_service_available"]


def test_schedule_preview_skips_early_completion(demo):
    client, service, fake, clock = demo
    action = setup_action(client)
    path = f"/actions/{action['id']}/schedule"
    entry = client.post(
        f"/actions/{action['id']}/entries/today", json={"time_zone": "UTC", "adaptive": True}
    ).json()
    confirm(client, action, entry)
    assert client.get(path).json()["next_reminder_at"] == "2026-12-01T19:00:00Z"
    clock.instant += timedelta(minutes=30)
    assert service.run(UUID(action["id"])).status == "ineligible"
    assert not fake.reminder_calls


def test_schedule_edit_cancels_in_flight_reminder(demo):
    client, service, fake, clock = demo
    action = setup_action(client)
    path = f"/actions/{action['id']}/schedule"
    clock.instant += timedelta(minutes=30)
    fake.release_reminder = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(service.run, UUID(action["id"]))
        try:
            assert fake.reminder_started.wait(5)
            current = client.get(path).json()["action"]
            changed = client.put(
                path,
                json={
                    "cadence": "daily",
                    "weekly_weekday": None,
                    "preferred_check_in_time": "21:00",
                    "preferred_time_zone": "Europe/Belgrade",
                    "expected_revision": current["revision"],
                },
            )
            assert changed.status_code == 200
        finally:
            fake.release_reminder.set()
        assert run.result(timeout=5).status == "cancelled"
    assert client.get("/reminders/mood").json()["reminders"] == []
    assert client.get(path).json()["next_reminder_at"] == "2026-11-30T20:00:00Z"
    cancelled = occurrence_for(service, action)
    assert cancelled.status == "cancelled" and cancelled.reason == "schedule_changed"
    clock.instant += timedelta(hours=1)
    assert service.run(UUID(action["id"])).status == "ready"
    ready = occurrence_for(service, action)
    assert ready.id == cancelled.id and ready.provider_attempts == 2
    assert ready.action_revision > cancelled.action_revision


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize(
    "entry_state", ["untouched", "started", "confirmed", "missed", "opened_during_dispatch"]
)
def test_move_ready_reminder_after_schedule_edit(demo, monkeypatch, legacy, entry_state):
    client, service, fake, clock = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    clock.instant += timedelta(minutes=30)
    first = service.run(action_id)
    assert first.status == "ready"
    original = occurrence_for(service, action)
    if legacy:
        service.actions._atomic_write(
            service.actions._reminder_path(action_id, original.id),
            {"card": original.card.model_dump(mode="json")},
        )
    open_path = f"/reminders/mood/{action_id}/{first.reminder_id}/open"
    if entry_state in ("started", "confirmed"):
        opened = client.post(open_path)
        assert opened.status_code == 200
        if entry_state == "confirmed":
            confirm(client, action, opened.json())

    path = f"/actions/{action_id}/schedule"
    change = client.put(
        path,
        json={
            "cadence": "daily",
            "weekly_weekday": None,
            "preferred_check_in_time": "15:00" if legacy else "21:00",
            "preferred_time_zone": "America/New_York" if legacy else "Europe/Belgrade",
            "expected_revision": client.get(path).json()["action"]["revision"],
        },
    )
    assert change.status_code == 200
    assert client.get("/reminders/mood").json()["reminders"] == []
    assert client.post(open_path).status_code == 410
    expected_day = "2026-12-01" if entry_state in ("started", "confirmed") else "2026-11-30"
    assert change.json()["next_reminder_at"] == expected_day + "T20:00:00Z"
    clock.instant += timedelta(hours=1)
    if entry_state == "missed":
        clock.instant += timedelta(minutes=15)
        assert client.get(path).json()["next_reminder_at"] == "2026-12-01T20:00:00Z"
    worker = restarted(service)
    if entry_state == "opened_during_dispatch":
        save = worker.actions.save_mood_reminder

        def open_before_publication(previous, occurrence, **kwargs):
            # A manual check-in starts between the read and the compare-and-save.
            manual = worker.actions.open_daily(action_id, "UTC", adaptive=True, at=clock.instant)
            assert manual.id == original.entry_id
            return save(previous, occurrence, **kwargs)

        monkeypatch.setattr(worker.actions, "save_mood_reminder", open_before_publication)
    worker.run(action_id)
    worker.run(action_id)
    cards = client.get("/reminders/mood").json()["reminders"]
    if entry_state != "untouched":
        assert cards == []
        assert client.post(open_path).status_code == 410
        if entry_state != "missed":
            assert not service.actions.load_entry(action_id, original.entry_id).prepared_only
    else:
        assert [(card["id"], card["entry_id"]) for card in cards] == [
            (str(original.id), str(original.entry_id))
        ]
        entry = client.post(open_path).json()
        assert entry["id"] == str(original.entry_id)
        assert (
            entry["check_in_time_zone"]
            == cards[0]["time_zone"]
            == ("America/New_York" if legacy else "Europe/Belgrade")
        )
    assert len(fake.reminder_calls) == 1


def test_recovery_after_opening_saved_before_occurrence(demo, monkeypatch):
    client, service, fake, clock = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    clock.instant += timedelta(minutes=30)
    original = service.actions._atomic_write

    def fail_ready(path, payload):
        if (
            path.parent.parent == service.actions.reminders_directory
            and payload.get("status") == "ready"
        ):
            raise ActionStorageError("fictional interrupted publication")
        original(path, payload)

    with monkeypatch.context() as patch:
        patch.setattr(service.actions, "_atomic_write", fail_ready)
        with pytest.raises(ActionStorageError):
            service.run(action_id)
    pending = occurrence_for(service, action)
    assert pending.status == "pending" and pending.provider_attempts == 1
    saved = service.actions.load_entry(action_id, pending.entry_id)
    assert saved.ai_preparation.status == "ready"
    assert client.get("/reminders/mood").json()["reminders"] == []
    recovered = restarted(service)
    assert recovered.run(action_id).status == "pending"
    clock.instant += timedelta(seconds=91)
    assert recovered.run(action_id).status == "ready"
    ready = occurrence_for(recovered, action)
    assert ready.provider_attempts == 2 and ready.entry_id == pending.entry_id
    assert fake.reminder_calls[-1][1]["opening_already_saved"]
    assert (
        recovered.actions.load_entry(action_id, ready.entry_id).ai_preparation
        == saved.ai_preparation
    )
    assert restarted(recovered).run(action_id).status == "ready"
    assert len(fake.reminder_calls) == 2


@pytest.mark.parametrize(
    ("expired", "attempts", "expected"),
    [(False, 1, "ready"), (True, 1, "cancelled"), (False, 2, "failed")],
)
def test_restart_claim_before_entry_attachment(demo, expired, attempts, expected):
    client, service, fake, clock = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    active = service.actions.load_mood_action(action_id)
    clock.instant += timedelta(minutes=30)
    claim = MoodReminderOccurrence(
        id=mood_reminder_id(action_id, date(2026, 11, 30)),
        action_id=action_id,
        local_date=date(2026, 11, 30),
        time_zone="Europe/Belgrade",
        action_revision=active.revision,
        scheduled_at=clock.instant,
        generation_deadline=clock.instant + timedelta(minutes=15),
        expires_at=datetime(2026, 11, 30, 23, tzinfo=UTC),
        status="pending",
        claim_id=uuid4(),
        claimed_at=clock.instant,
        provider_attempts=attempts,
    )
    assert service.actions.save_mood_reminder(None, claim, action=active, at=clock.instant)
    recovered = restarted(service)
    clock.instant += timedelta(minutes=20 if expired else 2)
    result = recovered.run(action_id)
    occurrence = occurrence_for(recovered, action)
    assert result.status == expected and occurrence.status == expected
    if expired:
        assert occurrence.reason == "window_ended"
        assert not fake.reminder_calls
    elif attempts == 2:
        assert occurrence.reason == "attempts_exhausted" and occurrence.provider_attempts == 2
        assert not fake.reminder_calls
    else:
        assert result.status == "ready" and occurrence.entry_id is not None
        assert occurrence.provider_attempts == 2 and len(fake.reminder_calls) == 1


def test_legacy_occurrences_consume_day_without_regeneration(demo):
    client, service, fake, clock = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "ready"
    first = occurrence_for(service, action)
    service.actions._atomic_write(
        service.actions._reminder_path(action_id, first.id),
        {"card": first.card.model_dump(mode="json")},
    )
    assert client.get("/reminders/mood").json()["reminders"][0]["id"] == str(first.id)
    assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "ready"
    clock.instant += timedelta(days=1)
    next_id = mood_reminder_id(action_id, date(2026, 12, 1))
    service.actions._atomic_write(
        service.actions._reminder_path(action_id, next_id), {"card": None}
    )
    assert client.post(run_endpoint(action), headers=HEADERS).json()["reason"] == "legacy_unknown"
    assert len(fake.reminder_calls) == 1


def test_reminder_waits_for_manual_preparation_without_spending_attempt(demo):
    client, service, fake, _ = demo
    action = setup_action(client)
    path = f"/actions/{action['id']}/entries"
    entry = client.post(f"{path}/today", json={"time_zone": "UTC", "adaptive": True}).json()
    fake.release = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        manual = pool.submit(client.post, f"{path}/{entry['id']}/prepare", json={})
        try:
            assert fake.started.wait(5)
            assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "pending"
            pending = occurrence_for(service, action)
            assert pending.status == "pending" and pending.claim_id is None
            assert pending.provider_attempts == 0 and not fake.reminder_calls
        finally:
            fake.release.set()
        prepared = manual.result(timeout=5).json()
    assert prepared["ai_preparation"]["status"] == "ready"
    assert client.post(run_endpoint(action), headers=HEADERS).json()["status"] == "ready"
    assert fake.reminder_calls[0][1]["opening_already_saved"]
    assert occurrence_for(service, action).entry_id == UUID(entry["id"])


@pytest.mark.parametrize("remove_action", [False, True])
def test_reminder_does_not_recreate_deleted_data(demo, remove_action):
    client, service, fake, _ = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    fake.release_reminder = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(client.post, run_endpoint(action), headers=HEADERS)
        try:
            assert fake.reminder_started.wait(5)
            pending = occurrence_for(service, action)
            path = f"/actions/{action_id}"
            if not remove_action:
                path += f"/entries/{pending.entry_id}"
            assert client.delete(path).status_code == 204
        finally:
            fake.release_reminder.set()
        assert run.result(timeout=5).json()["status"] == "cancelled"
    assert client.get("/reminders/mood").json()["reminders"] == []
    if remove_action:
        assert not (service.actions.reminders_directory / str(action_id)).exists()
        assert not service.actions._entry_directory(action_id).exists()
    else:
        cancelled = occurrence_for(service, action)
        assert cancelled.status == "cancelled" and cancelled.reason == "entry_deleted"
        assert client.get(f"/actions/{action_id}/entries").json()["entries"] == []


def test_local_midnight_caps_generation_window(demo):
    client, service, fake, clock = demo
    action = setup_action(client)
    action_id = UUID(action["id"])
    path = f"/actions/{action_id}/schedule"
    active = client.get(path).json()["action"]
    assert (
        client.put(
            path,
            json={
                "cadence": "daily",
                "weekly_weekday": None,
                "preferred_check_in_time": "23:59",
                "preferred_time_zone": "Europe/Belgrade",
                "expected_revision": active["revision"],
            },
        ).status_code
        == 200
    )
    clock.instant = datetime(2026, 11, 30, 22, 59, tzinfo=UTC)
    fake.release_reminder = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(service.run, action_id)
        try:
            assert fake.reminder_started.wait(5)
            pending = occurrence_for(service, action)
            assert (
                pending.generation_deadline
                == pending.expires_at
                == datetime(2026, 11, 30, 23, tzinfo=UTC)
            )
            clock.instant += timedelta(minutes=1)
        finally:
            fake.release_reminder.set()
        assert run.result(timeout=5).status == "cancelled"
    assert occurrence_for(service, action).reason == "window_ended"
    assert client.get("/reminders/mood").json()["reminders"] == []


def test_check_in_category_controls_legacy_and_shared_reminders(demo):
    client, service, _, _ = demo
    action = setup_action(client)
    action_id = action["id"]
    run = client.post(run_endpoint(action), headers=HEADERS).json()
    assert run["status"] == "ready"
    tap = f"/reminders/check_in/{action_id}/{run['reminder_id']}/open"
    assert client.get("/reminders").json()["reminders"][0]["kind"] == "check_in"
    assert (
        client.put("/reminders/preferences/check_ins", json={"enabled": False}).status_code == 200
    )
    assert client.get("/reminders/mood").json()["reminders"] == []
    assert client.get("/reminders").json()["reminders"] == []
    assert client.post(tap).status_code == 410
    assert service.actions.load_mood_action(UUID(action_id)).reminders_enabled
    assert client.put("/reminders/preferences/sessions", json={"enabled": False}).json() == {
        "sessions": False,
        "actions": True,
        "check_ins": False,
    }
    assert client.put("/reminders/preferences/check_ins", json={"enabled": True}).status_code == 200
    assert client.post(tap).json()["kind"] == "check_in"
