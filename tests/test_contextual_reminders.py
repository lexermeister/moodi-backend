"""Why a reminder matters, across every category. The person and session here are fictional."""

import json
import logging
from contextlib import closing, contextmanager
from datetime import timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.schemas.reminder_context import ReminderContextReply
from app.services.expo_push import ExpoPush
from app.services.reminder_context import ACTION_CONTEXT, SESSION_CONTEXT
from app.services.transcription import OpenAIMoodPreparationGenerator
from tests.reminder_context_fixture import (
    BREATHING,
    EMAIL,
    FOCUS,
    NOW,
    PRIVATE,
    SENTENCES,
    TOPIC,
    WALK,
    WALK_AGREEMENT,
    ReminderContextClient,
    ReminderWorld,
    reminder_app,
)
from tests.test_workspaces import ORIGIN, open_workspace

DUE = NOW + timedelta(minutes=1)
INVENTED = ReminderContextReply(reason="because you promised your sister a 30-minute run")
ACTIONS = [
    ("activity", "10-minute walk", [WALK, WALK_AGREEMENT]),
    ("practice", "Box breathing", [BREATHING, "Do box breathing before meetings."]),
    ("todo", "Email manager", [EMAIL, "Email your manager about your hours."]),
]


@contextmanager
def world(recordings_dir, fake=None, *, now=NOW, **settings):
    fake = fake or ReminderContextClient()
    with reminder_app(recordings_dir, fake, **settings) as browser:
        moodi = ReminderWorld(browser, browser.app.state, now)
        moodi.fake = fake
        yield moodi


@contextmanager
def planned(recordings_dir, kind="activity", *, repeat=None, settings=None, **options):
    with world(recordings_dir, **options) as moodi:
        moodi.share_session()
        moodi.approve(kind, settings=settings)
        moodi.schedule(kind, DUE, repeat=repeat)
        yield moodi


def context_file(moodi, kind="activity"):
    directory = moodi.services.action_service.reminders_directory
    return directory / moodi.actions[kind]["id"] / "context.json"


@pytest.mark.parametrize(("kind", "name", "sources"), ACTIONS)
def test_every_action_reminder_names_the_step_and_why_it_matters(
    recordings_dir, kind, name, sources
):
    with planned(recordings_dir, kind) as moodi:
        assert moodi.tick()["reminders"] == [] and moodi.fake.requests == []
        [item] = moodi.tick(minutes=1)["reminders"]
        assert item["kind"] == kind
        card = item["card"]
        assert card["text"] == name
        assert card["context"] == SENTENCES[name]

        [request] = moodi.fake.requests
        assert name in request["step"]
        assert request["sources"] == sources
        assert request["store"] is False
        tap = f"/reminders/{kind}/{card['action_id']}/{card['id']}/open"
        opened = moodi.request("POST", tap)
        assert opened["kind"] == kind


def test_a_session_reminder_prepares_the_person_for_the_appointment(recordings_dir):
    with world(recordings_dir) as moodi:
        moodi.share_session()
        # 00:30 on Saturday in Belgrade is still Friday in UTC.
        moodi.book_session(DUE.replace(day=11, hour=23, minute=30), time_zone="Europe/Belgrade")
        moodi.now = NOW.replace(hour=22, minute=30)
        session = moodi.tick()["session"]
        assert session["text"] == "Your next session is tomorrow."
        assert session["context"] == SENTENCES[None]
        [request] = moodi.fake.requests
        assert request["sources"] == [TOPIC] and "step" not in request
        assert moodi.request("POST", f"/reminders/session/{session['id']}/open") == session

        moodi.now = NOW.replace(day=11, hour=12)
        assert moodi.feed()["session"]["text"] == "Your next session is today."


def test_a_two_day_lead_counts_the_days(recordings_dir):
    with world(recordings_dir) as moodi:
        moodi.book_session(NOW + timedelta(hours=48), lead_hours=48)
        session = moodi.tick()["session"]
        assert session["text"] == "Your next session is in 2 days."
        assert session["context"] == SESSION_CONTEXT
        assert moodi.fake.requests == []


def test_only_the_approved_step_and_reviewed_words_reach_the_provider(recordings_dir):
    with planned(recordings_dir, "activity") as moodi:
        moodi.schedule("activity", DUE, repeat="daily")
        moodi.book_session(DUE + timedelta(hours=24))
        moodi.tick(minutes=1)
        assert len(moodi.fake.requests) == 2
        sent = json.dumps(moodi.fake.requests, default=str)
        for private in (PRIVATE, FOCUS, BREATHING, EMAIL, "daily", "15:01", "2026"):
            assert private not in sent


def test_an_unreviewed_summary_is_never_used(recordings_dir):
    with world(recordings_dir) as moodi:
        moodi.share_session(reviewed=False)
        moodi.approve("activity")
        moodi.schedule("activity", DUE)
        moodi.book_session(DUE + timedelta(hours=24))
        feed = moodi.tick(minutes=1)
        assert feed["session"]["context"] == SESSION_CONTEXT
        [request] = moodi.fake.requests
        assert request["sources"] == [WALK]


@pytest.mark.parametrize(
    ("replies", "calls"),
    [
        ([TimeoutError("PRIVATE PROVIDER ERROR")], 1),
        ([RuntimeError("PRIVATE PROVIDER ERROR")], 1),
        ([INVENTED, INVENTED], 2),
        ([ReminderContextReply(reason=None)], 1),
    ],
    ids=["timeout", "provider-error", "ungrounded", "nothing-to-add"],
)
@pytest.mark.parametrize("category", ["activity", "practice", "todo", "session"])
def test_a_provider_problem_falls_back_without_losing_the_reminder(
    recordings_dir, caplog, category, replies, calls
):
    caplog.set_level(logging.INFO, logger="moodi")
    with world(recordings_dir) as moodi:
        moodi.share_session()
        if category == "session":
            moodi.book_session(DUE + timedelta(hours=24))
        else:
            moodi.approve(category)
            moodi.schedule(category, DUE)
        moodi.fake.replies = list(replies)
        feed = moodi.tick(minutes=1)
        for _ in range(3):
            assert moodi.tick(seconds=15) == feed
        if category == "session":
            assert feed["session"]["context"] == SESSION_CONTEXT
        else:
            assert feed["reminders"][0]["card"]["context"] == ACTION_CONTEXT
        assert len(moodi.fake.requests) == calls
    assert "PRIVATE" not in caplog.text and "sister" not in caplog.text


@pytest.mark.parametrize("off", ["feature", "key"])
def test_reminders_work_without_contextual_wording(recordings_dir, off):
    with planned(recordings_dir, "todo", contextual_reminders_enabled=off != "feature") as moodi:
        if off == "key":
            moodi.services.reminder_context_service.generator = OpenAIMoodPreparationGenerator(
                None, "mock"
            )
        moodi.book_session(DUE + timedelta(hours=24))
        feed = moodi.tick(minutes=1)
        assert feed["session"]["context"] == SESSION_CONTEXT
        [item] = feed["reminders"]
        assert item["card"]["text"] == "Email manager"
        assert item["card"]["context"] == ACTION_CONTEXT
        assert moodi.fake.requests == []


def test_an_ungrounded_sentence_gets_one_correction(recordings_dir):
    with planned(recordings_dir) as moodi:
        moodi.fake.replies = [INVENTED]
        moodi.tick(minutes=1)
        assert moodi.card()["context"] == SENTENCES["10-minute walk"]
        first, second = moodi.fake.requests
        assert "correction" not in first
        assert second["correction"] and "sister" not in second["correction"]


def test_repeated_ticks_and_a_restart_reuse_the_saved_sentence(recordings_dir):
    with planned(recordings_dir) as moodi:
        for _ in range(3):
            moodi.tick(seconds=60 if moodi.now < DUE else 15)
        first = moodi.card()
        assert len(moodi.fake.requests) == 1
        now = moodi.now
    with world(recordings_dir, now=now) as moodi:
        moodi.tick()
        assert moodi.card() == first
        assert moodi.fake.requests == []


def test_a_request_interrupted_by_a_restart_still_counts(recordings_dir):
    class Stopped(BaseException):
        pass

    def stop():
        raise Stopped

    with planned(recordings_dir) as moodi:
        moodi.now = DUE
        service = moodi.services.recurring_reminder_service
        for expected in (1, 2, 2):
            moodi.fake.replies = [stop]
            if expected == len(moodi.fake.requests):
                service.run(moodi.action_id("activity"))
            else:
                with pytest.raises(Stopped):
                    service.run(moodi.action_id("activity"))
            assert len(moodi.fake.requests) == expected
        assert moodi.card()["context"] == ACTION_CONTEXT


@pytest.mark.parametrize("kind", ["activity", "practice", "todo"])
def test_each_repeat_gets_its_own_sentence(recordings_dir, kind):
    with planned(recordings_dir, kind, repeat="daily") as moodi:
        moodi.tick(minutes=1)
        first = moodi.card()
        moodi.fake.replies = [ReminderContextReply(reason=None)]
        moodi.tick(days=1)
        second = moodi.card()
        assert second["id"] != first["id"]
        assert second["context"] == ACTION_CONTEXT


def test_a_removed_detail_is_not_sent_again_with_the_next_repeat(recordings_dir):
    with planned(recordings_dir, repeat="daily") as moodi:
        moodi.review_summary({WALK_AGREEMENT: "Take a walk to plan a surprise party."})
        moodi.fake.replies = [ReminderContextReply(reason="to plan a surprise party")]
        moodi.tick(minutes=1)
        assert "surprise party" in moodi.card()["context"]
        moodi.review_summary({WALK_AGREEMENT: None})
        moodi.tick(days=1)
        _, request = moodi.fake.requests
        assert "surprise" not in json.dumps(request)
        assert request.keys() == {"model", "store", "step", "sources"}


@pytest.mark.parametrize(
    ("excerpt", "reason", "sources"),
    [
        ("I don't want to feel rushed.", "I don't want to feel rushed", []),
        ("I want to talk to Alex.", "talk to Alex", ["I want to talk to Alex."]),
        ("I'll walk to talk to Alex.", "to talk to Alex", ["I'll walk to talk to Alex."]),
    ],
    ids=["reversal", "reviewed-name", "name"],
)
def test_an_unclear_or_named_reason_shows_neutral_wording(
    recordings_dir, caplog, excerpt, reason, sources
):
    caplog.set_level(logging.INFO, logger="moodi")
    fake = ReminderContextClient(excerpts={"C1": excerpt})
    fake.replies = [ReminderContextReply(reason=reason)] * 2
    with planned(recordings_dir, fake=fake) as moodi:
        moodi.review_summary({WALK_AGREEMENT: None})
        moodi.tick(minutes=1)
        assert moodi.card()["context"] == ACTION_CONTEXT
        assert [request["sources"] for request in fake.requests] == (
            [sources] * 2 if sources else []
        )
        for request in fake.requests[1:]:
            assert "Alex" not in request["correction"]
    assert "Alex" not in caplog.text and "rushed" not in caplog.text


def test_moving_a_repeat_after_it_went_out_waits_for_the_next_day(recordings_dir):
    with planned(recordings_dir, repeat="daily") as moodi:
        moodi.tick(minutes=1)
        moodi.schedule("activity", DUE + timedelta(hours=1), repeat="daily")
        assert moodi.tick(hours=1)["reminders"] == []
        assert len(moodi.fake.requests) == 1
        moodi.tick(days=1)
        assert moodi.card()["context"] == SENTENCES["10-minute walk"]
        assert len(moodi.fake.requests) == 2


def test_a_legacy_recurring_reminder_is_contextual_too(recordings_dir):
    with world(recordings_dir) as moodi:
        moodi.share_session()
        moodi.approve("practice")
        path = f"/actions/{moodi.actions['practice']['id']}/recurring-reminder"
        rule = {"time": "15:01", "time_zone": "UTC", "cadence": "daily"}
        moodi.request("PUT", path, {"expected_revision": 0, "rule": rule})
        moodi.tick(minutes=1)
        assert moodi.card()["context"] == SENTENCES["Box breathing"]


def test_a_change_to_the_reviewed_reason_withdraws_the_sentence(recordings_dir):
    with planned(recordings_dir) as moodi:
        moodi.tick(minutes=1)
        assert moodi.card()["context"] == SENTENCES["10-minute walk"]
        moodi.review_summary({WALK_AGREEMENT: None})
        assert moodi.card()["context"] == ACTION_CONTEXT
        assert len(moodi.fake.requests) == 1


def complete(moodi, kind):
    action = moodi.actions[kind]
    path = f"/actions/{action['id']}"
    if kind == "todo":
        moodi.request("PUT", f"{path}/completion")
        return
    outcome = {
        "action_revision": action["revision"],
        "expected_revision": 0,
        "status": "draft",
        "relevant_date": moodi.now.date().isoformat(),
    }
    if kind == "activity":
        outcome["selection"] = {
            "origin": "agreed",
            "source_ids": action["source_ids"],
            "label": "10-minute walk",
        }
    attempt = f"{path}/{kind}-attempts/{uuid4()}"
    draft = moodi.request("PUT", attempt, outcome)
    done = {"expected_revision": draft["revision"], "status": "confirmed", "outcome": "completed"}
    moodi.request("PUT", attempt, outcome | done)


@pytest.mark.parametrize("kind", ["activity", "practice", "todo"])
@pytest.mark.parametrize("change", ["completed", "deleted", "category off", "rescheduled"])
def test_a_change_made_while_writing_wins_over_the_reminder(recordings_dir, kind, change):
    with planned(recordings_dir, kind) as moodi:

        def interrupt():
            if change == "completed":
                complete(moodi, kind)
            elif change == "deleted":
                moodi.request("DELETE", f"/actions/{moodi.actions[kind]['id']}")
            elif change == "category off":
                moodi.request("PUT", "/reminders/preferences/actions", {"enabled": False})
            else:
                moodi.schedule(kind, DUE + timedelta(hours=2))

        moodi.fake.replies = [interrupt]
        assert moodi.tick(minutes=1)["reminders"] == []
        assert moodi.tick(seconds=15)["reminders"] == []
        assert len(moodi.fake.requests) == 1
        if change == "deleted":
            assert not context_file(moodi, kind).parent.exists()


def test_moving_a_session_while_writing_never_announces_the_old_time(recordings_dir):
    with world(recordings_dir) as moodi:
        moodi.share_session()
        moodi.book_session(DUE + timedelta(hours=24))
        moodi.fake.replies = [lambda: moodi.book_session(DUE + timedelta(days=3))]
        assert moodi.tick(minutes=1)["session"] is None
        assert moodi.tick(days=2)["session"]["text"] == "Your next session is tomorrow."


def test_nothing_is_written_when_no_reminder_will_be_sent(recordings_dir):
    with planned(recordings_dir, "todo") as moodi:
        moodi.book_session(DUE + timedelta(hours=24))
        for category in ("sessions", "actions"):
            moodi.request("PUT", f"/reminders/preferences/{category}", {"enabled": False})
        feed = moodi.tick(minutes=1)
        assert feed["session"] is None and feed["reminders"] == []
        for category in ("sessions", "actions"):
            moodi.request("PUT", f"/reminders/preferences/{category}", {"enabled": True})
        # The 15-minute delivery window has passed.
        feed = moodi.tick(minutes=15)
        assert feed["session"] is None and feed["reminders"] == []
        assert moodi.fake.requests == []


def test_a_late_reminder_skips_the_provider(recordings_dir):
    with planned(recordings_dir, "todo") as moodi:
        moodi.tick(minutes=15, seconds=30)
        assert moodi.card()["context"] == ACTION_CONTEXT
        assert moodi.fake.requests == []


def test_sensitive_agreements_are_not_sent_for_wording(recordings_dir):
    fake = ReminderContextClient(
        excerpts={"C1": "I'll take a walk instead of skipping my medication."}
    )
    fake.replies = [ReminderContextReply(reason="to give yourself a pause")]
    with planned(recordings_dir, fake=fake) as moodi:
        moodi.tick(minutes=1)
        [request] = fake.requests
        assert request["sources"] == [WALK_AGREEMENT]
        assert "to give yourself a pause" in moodi.card()["context"]
    settings = {"title": "Ask about dose", "exact_task": "Ask about my medication dose"}
    with planned(recordings_dir / "other", "todo", settings=settings) as moodi:
        moodi.tick(minutes=1)
        assert moodi.card()["context"] == ACTION_CONTEXT
        assert moodi.fake.requests == []


def test_a_long_edited_point_is_not_sent(recordings_dir):
    with planned(recordings_dir) as moodi:
        moodi.review_summary({WALK_AGREEMENT: "Take a walk to rest. " * 40})
        moodi.tick(minutes=1)
        [request] = moodi.fake.requests
        assert request["sources"] == [WALK]


def test_unreadable_context_never_blocks_the_feed(recordings_dir):
    with planned(recordings_dir) as moodi:
        moodi.tick(minutes=1)
        context_file(moodi).write_text("{broken", encoding="utf-8")
        assert moodi.card()["context"] == ACTION_CONTEXT


def test_push_and_logs_never_carry_the_reason(recordings_dir, caplog):
    caplog.set_level(logging.DEBUG)
    pushes = []

    def provider(request):
        pushes.append(request.content.decode())
        return httpx.Response(200, json={"data": {"status": "ok", "id": "ticket"}})

    with planned(recordings_dir, "activity") as moodi:
        moodi.services.push_reminders.provider = ExpoPush(
            None, transport=httpx.MockTransport(provider)
        )
        token = {"token": "ExpoPushToken[fictional-token]"}
        moodi.request("PUT", f"/reminders/push/devices/{uuid4()}", token, 204)
        moodi.book_session(DUE + timedelta(hours=24))
        moodi.tick(minutes=1)
        moodi.tick(seconds=15)
        assert len(pushes) == 2
        for payload in map(json.loads, pushes):
            assert payload["title"] == "Moodi"
            assert payload["body"] == "You have a reminder in Moodi."
            assert payload["data"].keys() == {"reminderId"}
    for private in ("walk", "space for", "went"):
        assert private not in caplog.text.casefold()


def test_context_stays_with_its_owner(tmp_path):
    fake = ReminderContextClient()
    app = reminder_app(tmp_path, fake, workspace_origin=ORIGIN).app

    def visitor():
        return TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN})

    with visitor() as first, closing(visitor()) as second:
        registry = app.state.workspace_registry
        worlds = []
        for browser in (first, second):
            workspace = open_workspace(browser)
            with registry.background_services(workspace) as services:
                worlds.append(
                    ReminderWorld(browser, services or registry.services[workspace], NOW, "/api")
                )
        mine, theirs = worlds
        mine.share_session()
        mine.approve("activity")
        mine.schedule("activity", DUE)
        theirs.book_session(DUE + timedelta(hours=24))
        mine.now = theirs.now = DUE
        assert mine.tick()["reminders"][0]["card"]["context"] == SENTENCES["10-minute walk"]
        feed = theirs.tick()
        assert feed["reminders"] == []
        assert feed["session"]["context"] == SESSION_CONTEXT
        assert len(fake.requests) == 1
