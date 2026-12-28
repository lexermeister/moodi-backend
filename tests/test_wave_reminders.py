"""Opening a reminder in Wave. The person, the session and the clock are fictional."""

from contextlib import closing, contextmanager
from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.schemas.wave import WaveDecision
from app.services import actions as actions_module
from app.services.actions import ActionStorageError
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.reminder_context_fixture import (
    NOW,
    SENTENCES,
    TODAY,
    ReminderContextClient,
    ReminderWorld,
    reminder_app,
)
from tests.test_mood_reminders import ReminderClient, confirm, setup_action
from tests.test_private import A, B, auth_response, bearer, private_settings
from tests.test_wave_agent import answer
from tests.test_wave_offers import Chat
from tests.test_workspaces import ORIGIN, open_workspace

DUE = NOW + timedelta(minutes=1)
CLOSED = "That reminder has passed or changed, so I haven’t logged anything."
WALK_OPENING = f"10-minute walk\n{SENTENCES['10-minute walk']} Let me know how it goes."


class ReminderChat(Chat):
    """A chat that opens reminders and lists every model call its own turns make."""

    def __init__(self, client, fake, api=""):
        super().__init__(client)
        self.path = f"{api}/wave/{uuid4()}"
        self.calls = []
        self.answers = []
        self.sending = False
        parse = fake.responses.parse

        def counted(**kwargs):
            if self.sending:
                self.calls.append(kwargs["text_format"])
            if kwargs["text_format"] is WaveDecision and self.answers:
                return type("Parsed", (), {"output_parsed": self.answers.pop(0)})
            return parse(**kwargs)

        fake.responses.parse = counted

    def post(self, message, **extra):
        self.sending = True
        try:
            return super().post(message, **extra)
        finally:
            self.sending = False

    def open(self, reminder):
        return self.say("Open reminder", reminder=reminder)


def ref(kind, card, **changes):
    fields = ("action_id", "local_date", "time_zone")
    return {
        "kind": kind,
        "reminder_id": card["id"],
        **{key: card[key] for key in fields if key in card},
    } | changes


def ids(reply):
    return [choice["id"] for choice in reply["offer"]["choices"]]


def patient_files(root):
    """Everything saved for the person. The chat keeps its own turns in agent-runs."""
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and "agent-runs" not in path.parts
    }


@contextmanager
def published(recordings_dir, kind="activity", *, repeat=None, settings=None, fake=None, **changes):
    """One approved step whose reminder was published a moment ago."""
    fake = fake or ReminderContextClient()
    with reminder_app(recordings_dir, fake, wave_agent_enabled=True, **changes) as browser:
        moodi = ReminderWorld(browser, browser.app.state, NOW)
        moodi.fake = fake
        moodi.share_session()
        moodi.approve(kind, settings=settings)
        moodi.schedule(kind, DUE, repeat=repeat)
        moodi.tick(minutes=1)
        moodi.chat = ReminderChat(browser, fake)
        yield moodi


def attempts(moodi, kind="activity"):
    service = getattr(moodi.services, f"{kind}_attempt_service")
    return service.list_attempts(moodi.action_id(kind))


@pytest.mark.parametrize(
    ("kind", "name", "choices", "guided"),
    [
        (
            "activity",
            "10-minute walk",
            ["completed", "partly_completed", "skipped", "open_reminder"],
            ("Open activity", "activity"),
        ),
        (
            "practice",
            "Box breathing",
            ["open_reminder", "completed", "partly_completed", "skipped"],
            ("Practice now", "practice"),
        ),
        (
            "todo",
            "Email manager",
            ["completed", "partly_completed", "skipped", "open_reminder"],
            ("Open to-do", "todo"),
        ),
    ],
)
def test_opening_says_why_it_matters_and_saves_nothing(recordings_dir, kind, name, choices, guided):
    with published(recordings_dir, kind) as moodi:
        before = patient_files(recordings_dir)
        reply = moodi.chat.open(ref(kind, moodi.card()))
        assert reply["message"] == f"{name}\n{SENTENCES[name]} Let me know how it goes."
        assert reply["waiting"] and not reply["changed"] and reply["receipt"] is None
        # A destination on the reply would open the screen without a tap.
        assert reply["destination"] is None and not reply["can_skip"]
        assert reply["offer"]["kind"] == "outcome" and ids(reply) == choices
        [screen] = [choice for choice in reply["offer"]["choices"] if choice["destination"]]
        assert (screen["label"], screen["destination"]) == guided
        assert screen["action_id"] == moodi.actions[kind]["id"]
        assert moodi.chat.calls == []
        assert patient_files(recordings_dir) == before


def test_a_repeating_todo_reports_the_day_the_reminder_was_for(recordings_dir):
    with published(recordings_dir, "todo", repeat="daily") as moodi:
        card = moodi.card()
        assert card["local_date"] == TODAY.isoformat()
        moodi.chat.open(ref("todo", card))
        assert moodi.chat.tap("completed")["draft"]["day"] == TODAY.isoformat()
        assert not moodi.services.action_service.load_todo(moodi.action_id("todo")).outcomes
        saved = moodi.chat.tap("save")
        assert saved["receipt"]["occurrence_date"] == TODAY.isoformat()
        [entry] = moodi.services.action_service.load_todo(moodi.action_id("todo")).outcomes
        assert (entry.occurrence_date, entry.outcome) == (TODAY, "completed")


def test_a_session_reminder_only_offers_to_prepare(recordings_dir):
    with published(recordings_dir) as moodi:
        moodi.book_session(moodi.now + timedelta(hours=24))
        session = moodi.tick()["session"]
        before = patient_files(recordings_dir)
        reply = moodi.chat.open(ref("session", session))
        assert reply["message"] == f"Your next session is tomorrow. {SENTENCES[None]}"
        assert reply["offer"]["kind"] == "reminder" and not reply["waiting"]
        [choice] = reply["offer"]["choices"]
        assert (choice["label"], choice["destination"]) == ("Prepare for session", "brief")
        assert moodi.chat.calls == [] and patient_files(recordings_dir) == before

        moodi.book_session(moodi.now + timedelta(hours=30))
        assert moodi.chat.open(ref("session", session))["message"] == CLOSED


GENERAL = {"assignment_kind": "general", "agreed_activity": None}


class GeneralActivityClient(ReminderContextClient):
    """The session agreed on doing something enjoyable, without naming one activity."""

    def insights(self, source):
        result = super().insights(source)
        first, *others = result.action_candidates
        general = first.model_copy(update=GENERAL)
        return result.model_copy(update={"action_candidates": [general, *others]})


def test_an_activity_without_a_choice_yet_is_picked_in_the_guided_screen(recordings_dir):
    fake = GeneralActivityClient()
    with published(recordings_dir, settings=GENERAL, fake=fake) as moodi:
        reply = moodi.chat.open(ref("activity", moodi.card()))
        assert reply["message"].startswith("Take a 10-minute walk after work\n")
        assert ids(reply) == ["open_reminder"] and reply["waiting"]

        # Typed words still land on this reminder.
        moodi.chat.answers = [
            answer("continue_wave_report", activity="Painting", outcome="completed")
        ]
        moodi.chat.say("I painted for a while")
        moodi.chat.tap("save")
        [saved] = attempts(moodi)
        assert (saved.selection.label, saved.relevant_date) == ("Painting", TODAY)


@pytest.mark.parametrize("kind", ["activity", "practice", "todo"])
@pytest.mark.parametrize("repeat", ["daily", None])
def test_an_early_alert_never_asks_how_tomorrow_went(recordings_dir, kind, repeat):
    with published(recordings_dir, kind) as moodi:
        path = f"/actions/{moodi.actions[kind]['id']}/action-schedule"
        moodi.request(
            "PUT",
            path,
            {
                "expected_revision": moodi.request("GET", path)["revision"],
                "schedule": {
                    "date": (TODAY + timedelta(days=1)).isoformat(),
                    "time": "15:02",
                    "time_zone": "UTC",
                    "repeat": repeat,
                    "alert": "before_day",
                },
            },
        )
        [item] = moodi.tick(minutes=1)["reminders"]
        reply = moodi.chat.open(ref(kind, item["card"]))
        assert reply["offer"]["kind"] == "reminder" and len(ids(reply)) == 1
        assert "how it goes" not in reply["message"] and not reply["waiting"]


@contextmanager
def check_in(recordings_dir, monkeypatch):
    class Clock(datetime):
        instant = datetime(2026, 11, 30, 18, 30, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz or UTC)

    monkeypatch.setattr(actions_module, "datetime", Clock)
    fake = ReminderClient()
    with reminder_app(recordings_dir, fake, wave_agent_enabled=True) as client:
        client.app.state.mood_reminder_service.now = Clock.now
        action = setup_action(client)
        Clock.instant += timedelta(minutes=30)
        client.app.state.reminder_scheduler.tick()
        [card] = client.get("/reminders/mood").json()["reminders"]
        yield client, action, card, ReminderChat(client, fake), Clock


def test_a_check_in_stays_unstarted_until_the_guided_screen_opens(recordings_dir, monkeypatch):
    with check_in(recordings_dir, monkeypatch) as (client, action, card, chat, _):
        before = patient_files(recordings_dir)
        reply = chat.open(ref("check_in", card))
        assert reply["message"] == card["text"]
        assert reply["offer"]["kind"] == "reminder" and not reply["waiting"]
        [choice] = reply["offer"]["choices"]
        assert (choice["label"], choice["destination"], choice["kind"]) == (
            "Check in",
            "mood",
            "mood",
        )
        assert chat.calls == [] and patient_files(recordings_dir) == before
        assert client.get(f"/actions/{action['id']}/entries").json() == {"entries": []}

        # The guided route is unchanged and still opens the same prepared entry.
        opened = client.post(f"/reminders/check_in/{action['id']}/{card['id']}/open").json()
        assert opened["entry"]["id"] == card["entry_id"]


def test_a_finished_or_expired_check_in_is_closed(recordings_dir, monkeypatch):
    with check_in(recordings_dir, monkeypatch) as (client, action, card, chat, clock):
        entry = client.post(f"/reminders/mood/{action['id']}/{card['id']}/open").json()
        confirm(client, action, entry)
        assert chat.open(ref("check_in", card))["message"] == CLOSED
        clock.instant += timedelta(hours=6)
        assert chat.open(ref("check_in", card))["message"] == CLOSED
        assert chat.calls == []


def expire(moodi):
    moodi.now += timedelta(hours=10)


def reschedule(moodi):
    moodi.schedule("activity", DUE + timedelta(hours=2), repeat="daily")


def switch_off(moodi):
    path = f"/actions/{moodi.actions['activity']['id']}/action-schedule"
    current = moodi.request("GET", path)
    schedule = current["action"]["schedule"] | {"alert": "off"}
    body = {"expected_revision": current["revision"], "schedule": schedule}
    moodi.request("PUT", path, body)


def pause_category(moodi):
    moodi.request("PUT", "/reminders/preferences/actions", {"enabled": False})


def turn_off_service(moodi):
    moodi.services.recurring_reminder_service.enabled = False


def finish_elsewhere(moodi):
    chat = ReminderChat(moodi.http, moodi.fake)
    chat.open(ref("activity", moodi.card()))
    chat.tap("completed")
    chat.tap("save")


@pytest.mark.parametrize(
    "change",
    [expire, reschedule, switch_off, pause_category, turn_off_service, finish_elsewhere],
)
def test_a_reminder_that_no_longer_applies_offers_nothing(recordings_dir, change):
    with published(recordings_dir, repeat="daily") as moodi:
        reminder = ref("activity", moodi.card())
        change(moodi)
        before = patient_files(recordings_dir)
        reply = moodi.chat.open(reminder)
        assert reply["message"] == CLOSED
        assert reply["offer"] is None and not reply["waiting"] and not reply["changed"]
        assert moodi.chat.calls == [] and patient_files(recordings_dir) == before


@pytest.mark.parametrize(
    ("kind", "change"),
    [
        ("activity", {"reminder_id": str(uuid4())}),
        ("activity", {"action_id": str(uuid4())}),
        ("activity", {"local_date": "2026-12-09"}),
        ("activity", {"local_date": None}),
        ("activity", {"time_zone": "Europe/Belgrade"}),
        ("activity", {"time_zone": None}),
        ("practice", {}),
        ("todo", {}),
        ("check_in", {}),
        ("session", {"action_id": None}),
    ],
)
def test_every_part_of_the_reference_has_to_match(recordings_dir, kind, change):
    with published(recordings_dir) as moodi:
        moodi.book_session(moodi.now + timedelta(hours=24))
        moodi.tick()
        reply = moodi.chat.open(ref(kind, moodi.card(), **change))
        assert reply["message"] == CLOSED and reply["offer"] is None
        assert moodi.chat.calls == []


@pytest.mark.parametrize(
    "extra",
    [
        {"reminder": {"text": "You promised to call your sister."}},
        {"reminder": {"context": "Because your therapist said so."}},
        {"reminder": {"action_id": None}},
        {"reminder": {"kind": "session"}},
        {"reminder": {"kind": "note"}},
        {"cancel": True},
        {"activity_action_id": str(uuid4())},
        {"choice": {"offer_id": str(uuid4()), "choice_id": "completed"}},
    ],
)
def test_a_reference_cannot_carry_words_or_another_request(recordings_dir, extra):
    with published(recordings_dir) as moodi:
        reminder = ref("activity", moodi.card()) | extra.pop("reminder", {})
        moodi.chat.sequence = 1
        response = moodi.chat.post("Open reminder", reminder=reminder, **extra)
        assert response.status_code == 422


def test_an_outcome_is_saved_once_and_only_after_a_tap(recordings_dir):
    with published(recordings_dir) as moodi:
        reminder = ref("activity", moodi.card())
        assert moodi.chat.open(reminder)["message"] == WALK_OPENING
        assert attempts(moodi) == []
        moodi.chat.tap("completed")
        assert attempts(moodi) == []
        saved = moodi.chat.tap("save")
        assert saved["receipt"]["outcome"] == "completed"
        assert saved["receipt"]["day"] == TODAY.isoformat()
        assert moodi.chat.calls == []

        assert moodi.feed()["reminders"] == []
        assert moodi.chat.open(reminder)["message"] == CLOSED
        [attempt] = attempts(moodi)
        assert (attempt.status, attempt.relevant_date) == ("confirmed", date(2026, 12, 10))


@pytest.mark.parametrize("kind", ["activity", "practice", "todo"])
def test_a_step_logged_in_the_guided_screen_is_not_logged_again(recordings_dir, kind):
    with published(recordings_dir, kind) as moodi:
        moodi.chat.open(ref(kind, moodi.card()))
        action = moodi.services.action_service.load_action(moodi.action_id(kind))
        path = f"/actions/{action.id}"
        if kind == "todo":
            body = {
                "outcome": "partly_completed",
                "relevant_date": TODAY.isoformat(),
                "time_zone": "UTC",
                "expected_revision": action.revision,
            }
            moodi.request("PUT", f"{path}/outcome", body)
        else:
            body = {
                "status": "confirmed",
                "outcome": "partly_completed",
                "relevant_date": TODAY.isoformat(),
                "action_revision": action.revision,
                "expected_revision": 0,
            }
            if kind == "activity":
                body["selection"] = {
                    "origin": "agreed",
                    "label": action.settings.agreed_activity,
                    "source_ids": action.source_ids,
                }
            moodi.request("PUT", f"{path}/{kind}-attempts/{uuid4()}", body)
        before = patient_files(recordings_dir)

        reply = moodi.chat.tap("completed")
        if reply["waiting"]:
            reply = moodi.chat.tap("save")
        assert reply["receipt"] is None and not reply["changed"]
        assert patient_files(recordings_dir) == before and moodi.chat.calls == []


def test_a_repeated_turn_returns_the_first_reply(recordings_dir):
    with published(recordings_dir) as moodi:
        reminder = ref("activity", moodi.card())
        first = moodi.chat.open(reminder)
        again = moodi.chat.post("Open reminder", reminder=reminder)
        assert again.status_code == 409
        detail = again.json()["detail"]
        assert (detail["code"], detail["reply"]) == ("wave_turn_handled", first)
        saved = moodi.chat.tap("completed")
        assert saved["message"].startswith("Want to add")


def test_a_plan_that_changed_after_the_opening_is_left_unlogged(recordings_dir):
    with published(recordings_dir, repeat="daily") as moodi:
        moodi.chat.open(ref("activity", moodi.card()))
        reschedule(moodi)
        reply = moodi.chat.tap("completed")
        assert reply["message"] == "That plan has changed, so I’ll leave it unlogged."
        assert attempts(moodi) == [] and moodi.chat.calls == []


def test_the_person_can_leave_it_unlogged(recordings_dir):
    with published(recordings_dir) as moodi:
        opened = moodi.chat.open(ref("activity", moodi.card()))
        reply = moodi.chat.say("Don’t log it", cancel=True)
        assert reply["message"] == "Of course. I’ll leave it unlogged."
        assert "closed" in moodi.chat.tap("completed", opened["offer"])["message"]
        assert attempts(moodi) == [] and moodi.chat.calls == []


def test_the_newest_reminder_replaces_the_question_before_it(recordings_dir):
    with published(recordings_dir) as moodi:
        first = moodi.chat.open(ref("activity", moodi.card()))
        moodi.book_session(moodi.now + timedelta(hours=24))
        moodi.chat.open(ref("session", moodi.tick()["session"]))
        assert "closed" in moodi.chat.tap("completed", first["offer"])["message"]
        assert attempts(moodi) == []


def test_the_run_records_a_reminder_and_no_words_from_the_person(recordings_dir):
    with published(recordings_dir) as moodi:
        moodi.chat.open(ref("activity", moodi.card()))
        run = moodi.services.agent_runner._read(moodi.chat.path.rsplit("/", 1)[1])
        assert [item.role for item in run.wave_transcript] == ["assistant"]
        assert [(event.kind, event.choice, event.outcome) for event in run.snapshot.events] == [
            ("input", None, "wave_reminder_opened"),
            ("tool_call", "read_wave_reminders", None),
            ("observation", None, "wave_reminders_found"),
            ("verification", None, "wave_report_pending"),
        ]
        assert run.snapshot.status == "waiting_for_user"


def test_unreadable_storage_fails_so_the_guided_screen_can_open(recordings_dir, monkeypatch):
    with published(recordings_dir) as moodi:
        reminder = ref("activity", moodi.card())

        def broken(*_):
            raise ActionStorageError("Fictional storage failure")

        monkeypatch.setattr(moodi.services.recurring_reminder_service, "card", broken)
        reply = moodi.chat.open(reminder)
        assert reply["failed"] and reply["offer"] is None and moodi.chat.calls == []


def assert_a_reminder_stays_with_its_owner(visitors, fake, api):
    """The first person has a published reminder. The second tries to open the same one."""
    mine, theirs = [ReminderWorld(browser, services, NOW, api) for browser, services in visitors]
    mine.share_session()
    mine.approve("activity")
    mine.schedule("activity", DUE)
    mine.tick(minutes=1)
    theirs.now = DUE
    reminder = ref("activity", mine.card())

    stranger = ReminderChat(theirs.http, fake, api)
    assert stranger.open(reminder)["message"] == CLOSED
    # The same conversation id is a separate conversation for each owner.
    owner = ReminderChat(mine.http, fake, api)
    owner.path = stranger.path
    assert owner.open(reminder)["message"] == WALK_OPENING
    assert stranger.calls == owner.calls == []


def test_another_guest_cannot_open_the_reminder(tmp_path):
    fake = ReminderContextClient()
    app = reminder_app(tmp_path, fake, workspace_origin=ORIGIN, wave_agent_enabled=True).app

    def visitor():
        return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})

    with visitor() as first, closing(visitor()) as second:
        registry = app.state.workspace_registry
        visitors = []
        for browser in (first, second):
            workspace = open_workspace(browser)
            with registry.background_services(workspace) as services:
                visitors.append((browser, services or registry.services[workspace]))
        assert_a_reminder_stays_with_its_owner(visitors, fake, "/api")


def test_another_private_account_cannot_open_the_reminder(tmp_path):
    fake = ReminderContextClient()
    settings = private_settings(
        tmp_path,
        wave_agent_enabled=True,
        mood_reminders_enabled=True,
        contextual_reminders_enabled=True,
    )
    app = create_app_with_mocked_transcription(
        settings, fake, auth_transport=httpx.MockTransport(auth_response)
    )
    with (
        TestClient(app, headers=bearer("A")) as first,
        closing(TestClient(app, headers=bearer("B"))) as second,
    ):
        accounts = app.state.accounts
        visitors = [(first, accounts.for_owner(A)), (second, accounts.for_owner(B))]
        assert_a_reminder_stays_with_its_owner(visitors, fake, "/private-api")
        signed_out = first.post(
            f"/private-api/wave/{uuid4()}", headers={"Authorization": ""}, json={}
        )
        assert signed_out.status_code == 401
