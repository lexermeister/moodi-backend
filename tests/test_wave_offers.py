"""Tappable Wave choices and saved receipts come from stored state, never from model text."""

from contextlib import closing
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.schemas.actions import (
    PracticeAction,
    PracticeActionSettings,
    TodoAction,
    TodoActionSettings,
)
from tests.test_activity_attempts import action as activity_action
from tests.test_agent import guest, mock_check_in_models, review, sample  # noqa: F401
from tests.test_wave_agent import answer, mock_wave
from tests.test_workspaces import ORIGIN, open_workspace


class Chat:
    """One conversation as the app holds it: ordered turns, and a tap refers to the last offer."""

    def __init__(self, client):
        self.client = client
        self.path = f"/api/wave/{uuid4()}"
        self.sequence = 0
        self.reply = None

    def post(self, message, **extra):
        return self.client.post(
            self.path,
            json={
                "message": message,
                "sequence": self.sequence,
                "time_zone": "Europe/Belgrade",
                **extra,
            },
        )

    def say(self, message, **extra):
        self.sequence += 1
        response = self.post(message, **extra)
        assert response.status_code == 200, response.text
        self.reply = response.json()
        return self.reply

    def tap(self, choice_id, offer=None):
        offer = offer or self.reply["offer"]
        choice = next(item for item in offer["choices"] if item["id"] == choice_id)
        return self.say(
            choice["label"], choice={"offer_id": offer["id"], "choice_id": choice["id"]}
        )


def ids(reply):
    return [choice["id"] for choice in reply["offer"]["choices"]]


def write(actions, *items):
    for item in items:
        actions._atomic_write(actions._action_path(item.id), item.model_dump(mode="json"))


def practice_action():
    return PracticeAction(
        id=uuid4(),
        type="practise_relaxation_breathing",
        state="active",
        recording_id=uuid4(),
        transcript_version="source",
        candidate_id="C3",
        source_ids=["S1"],
        source_excerpt="Breathing",
        created_at=datetime.now(UTC),
        revision=1,
        settings=PracticeActionSettings(
            exact_task="Practice breathing", technique="Slow breathing"
        ),
    )


def todo_action(title="Call a friend"):
    return TodoAction(
        id=uuid4(),
        type="todo",
        state="active",
        recording_id=uuid4(),
        transcript_version="source",
        candidate_id="C2",
        source_ids=["S1"],
        source_excerpt=title,
        title=title,
        agreed_timing=None,
        settings=TodoActionSettings(exact_task=title, due_date=None),
        created_at=datetime.now(UTC),
        revision=1,
    )


@pytest.fixture
def planner(guest):  # noqa: F811
    """Count model calls so a tap that needs none can prove it."""
    client, fake, runner = guest
    calls = []

    def use(decide):
        def choose(facts):
            calls.append(facts)
            return decide(facts)

        mock_wave(fake, choose)
        return calls

    return client, fake, runner.tools.actions, use


def feeling(facts):
    if facts["pending_mood"] and facts["message"] == "Eight out of ten":
        return answer("continue_wave_mood", mood_value=8)
    if not facts["observations"]:
        return answer("read_wave_actions")
    return answer("log_wave_mood", matches=[0], mood_feeling="low")


def test_mood_consent_is_a_typed_choice_and_only_a_confirmed_save_gets_a_receipt(planner):
    client, fake, actions, use = planner
    target, draft = sample(client)
    action_id = review(client, target, draft)["action"]["id"]
    mock_check_in_models(fake)
    calls = use(feeling)

    chat = Chat(client)
    offered = chat.say("I've felt pretty low today")
    assert offered["offer"]["kind"] == "mood_consent"
    assert [(item["id"], item["role"]) for item in offered["offer"]["choices"]] == [
        ("log_mood", "accept"),
        ("not_now", "decline"),
    ]
    assert offered["receipt"] is None and not actions.list_entries(action_id)

    asked = len(calls)
    declined = chat.tap("not_now")
    assert "leave it unlogged" in declined["message"]
    assert declined["offer"] is None and declined["receipt"] is None and not declined["waiting"]
    assert not actions.list_entries(action_id)

    chat = Chat(client)
    chat.say("I've felt pretty low today")
    asked = len(calls)
    rating = chat.tap("log_mood")
    assert "how would you rate your mood" in rating["message"] and rating["offer"] is None
    assert len(calls) == asked, "Explicit consent does not need a model to interpret it"
    assert not actions.list_entries(action_id)
    details = chat.say("Eight out of ten")
    assert ids(details) == ["save_as_is"] and details["receipt"] is None
    assert not actions.list_entries(action_id)
    asked = len(calls)
    saved = chat.tap("save_as_is")
    assert len(calls) == asked and saved["changed"] and saved["offer"] is None
    (entry,) = actions.list_entries(action_id)
    assert entry.status == "confirmed" and entry.values.mood_value == 8
    assert saved["receipt"] == {
        "kind": "mood",
        "action_id": action_id,
        "entry_id": str(entry.id),
        "title": "Record mood",
        "day": entry.values.relevant_date.isoformat(),
        "occurrence_date": None,
        "time": None,
        "outcome": None,
        "actual_minutes": None,
        "mood_value": 8,
        "mood_label": None,
    }


def test_outcome_taps_report_only_the_open_action(planner):
    client, _, actions, use = planner
    activity = activity_action("specific")
    write(actions, activity)
    calls = use(lambda facts: pytest.fail("A typed outcome needs no planning"))
    chat = Chat(client)
    opened = chat.say("Open an activity check-in", activity_action_id=str(activity.id))
    assert opened["offer"]["kind"] == "outcome"
    assert ids(opened) == ["completed", "partly_completed", "skipped"]
    attempts = f"/api/actions/{activity.id}/activity-attempts"

    details = chat.tap("partly_completed")
    assert ids(details) == ["just_log"] and details["receipt"] is None
    assert client.get(attempts).json()["attempts"] == []
    saved = chat.tap("just_log")
    (attempt,) = client.get(attempts).json()["attempts"]
    assert attempt["outcome"] == "partly_completed" and attempt["status"] == "confirmed"
    receipt = saved["receipt"]
    assert receipt["kind"] == "activity" and receipt["entry_id"] == attempt["id"]
    assert receipt["title"] == "Call a friend" and receipt["day"] == attempt["relevant_date"]
    assert receipt["outcome"] == "partly_completed" and receipt["actual_minutes"] is None
    assert not calls

    again = chat.say("Open an activity check-in", activity_action_id=str(activity.id))
    assert "already logged" in again["message"]
    assert again["receipt"] is None and again["offer"] is None and not again["changed"]


def test_a_general_activity_asks_what_it_was_before_offering_an_outcome(planner):
    client, _, actions, _ = planner
    activity = activity_action("general")
    write(actions, activity)
    opened = Chat(client).say("Open an activity check-in", activity_action_id=str(activity.id))
    assert "What did you do?" in opened["message"] and opened["offer"] is None


def test_candidate_choices_are_real_actions_and_pin_the_one_that_was_tapped(planner, monkeypatch):
    client, _, actions, use = planner
    activity, todo = activity_action("specific"), todo_action()
    monkeypatch.setattr(actions, "_todo_is_approved", lambda _: True)
    monkeypatch.setattr(actions, "action_is_confirmed", lambda action: action.id == todo.id)
    write(actions, activity, todo)

    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        # Even if the planner keeps both, the tap already identified the action.
        return answer("complete_wave_action", matches=[0, 1], outcome="completed")

    use(decide)
    chat = Chat(client)
    asked = chat.say("I called a friend")
    assert asked["offer"]["kind"] == "action" and asked["can_skip"]
    choices = {item["kind"]: item for item in asked["offer"]["choices"]}
    assert choices["todo"]["id"] == choices["todo"]["action_id"] == str(todo.id)
    assert choices["todo"]["label"] == "Call a friend (To-do)"
    assert choices["activity"]["label"] == "Call a friend (activity)"
    assert actions.load_todo(todo.id).completed_at is None

    done = chat.tap(str(todo.id))
    assert done["changed"] and actions.load_todo(todo.id).completed_at
    outcome = actions.load_todo(todo.id).outcomes[-1]
    assert done["receipt"]["kind"] == "todo" and done["receipt"]["entry_id"] == str(outcome.id)
    assert done["receipt"]["outcome"] == "completed"
    assert done["receipt"]["day"] == outcome.relevant_date.isoformat()
    attempts = client.get(f"/api/actions/{activity.id}/activity-attempts").json()["attempts"]
    assert attempts == []


def test_a_tapped_action_that_left_the_plan_is_not_replaced_by_another(planner, monkeypatch):
    client, _, actions, use = planner
    first, second = activity_action("specific"), activity_action("specific")
    write(actions, first, second)

    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer("complete_wave_action", matches=[0], outcome="completed")

    use(decide)
    chat = Chat(client)
    chat.say("I called a friend")
    gone = first.id
    write(actions, first.model_copy(update={"state": "paused"}))
    reply = chat.tap(str(gone))
    assert "no longer in your plan" in reply["message"]
    assert reply["receipt"] is None and not reply["changed"]
    for item in (first, second):
        assert client.get(f"/api/actions/{item.id}/activity-attempts").json()["attempts"] == []


def test_clarifying_choices_need_real_candidates(planner):
    client, _, actions, use = planner
    write(actions, activity_action("specific"), practice_action())

    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        matches = {"Which?": [0, 1], "Unknown": [0, 7], "Open": []}[facts["message"]]
        return answer("clarify_wave", matches=matches, question="Which one did you finish?")

    use(decide)
    offered = Chat(client).say("Which?")
    assert {item["kind"] for item in offered["offer"]["choices"]} == {"activity", "practice"}
    assert Chat(client).say("Unknown")["offer"] is None
    assert Chat(client).say("Open")["offer"] is None


def test_a_practice_can_be_opened_or_reported(planner):
    client, _, actions, use = planner
    practice = practice_action()
    write(actions, practice)

    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer("open_wave_action", matches=[0])

    use(decide)
    chat = Chat(client)
    reply = chat.say("Let's do my breathing")
    start = reply["offer"]["choices"][0]
    assert start["destination"] == "practice" and start["action_id"] == str(practice.id)
    assert ids(reply)[1:] == ["completed", "partly_completed", "skipped"]
    # Opening the guided practice happens on the device. It can never be sent back as a report.
    assert not chat.tap(start["id"])["changed"]
    attempts = f"/api/actions/{practice.id}/practice-attempts"
    assert client.get(attempts).json()["attempts"] == []


def test_old_foreign_and_unknown_choices_never_log_anything(planner):
    client, _, actions, use = planner
    activity = activity_action("specific")
    write(actions, activity)
    use(lambda facts: answer("reply_wave", question="Thanks for telling me."))
    chat = Chat(client)
    offer = chat.say("Open an activity check-in", activity_action_id=str(activity.id))["offer"]
    chat.say("Actually, never mind")
    for ref in (
        {"offer_id": offer["id"], "choice_id": "completed"},
        {"offer_id": str(uuid4()), "choice_id": "completed"},
    ):
        reply = chat.say("Finished", choice=ref)
        assert "haven’t logged anything" in reply["message"]
        assert not reply["changed"] and reply["receipt"] is None

    other = Chat(client)
    reply = other.say("Finished", choice={"offer_id": offer["id"], "choice_id": "completed"})
    assert not reply["changed"]
    attempts = f"/api/actions/{activity.id}/activity-attempts"
    assert client.get(attempts).json()["attempts"] == []


def test_a_repeated_turn_returns_its_saved_reply_instead_of_running_again(planner):
    client, _, actions, use = planner
    activity = activity_action("specific")
    write(actions, activity)
    calls = use(lambda facts: answer("reply_wave", question="Hello."))
    chat = Chat(client)
    offer = chat.say("Open an activity check-in", activity_action_id=str(activity.id))["offer"]
    chat.tap("completed")
    saved = chat.tap("just_log")
    assert saved["receipt"] and not calls
    # The reply was lost on the way back. The same turn number is safe to send again.
    repeated = chat.post("Just log it", choice={"offer_id": offer["id"], "choice_id": "just_log"})
    assert repeated.status_code == 409
    assert repeated.json()["detail"] == {"code": "wave_turn_handled", "reply": saved}
    attempts = f"/api/actions/{activity.id}/activity-attempts"
    assert len(client.get(attempts).json()["attempts"]) == 1

    chat.sequence -= 1
    older = chat.post("Finished")
    assert older.status_code == 409 and isinstance(older.json()["detail"], str)
    chat.sequence += 1
    with closing(TestClient(client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as other:
        open_workspace(other)
        stranger = Chat(other)
        stranger.path, stranger.sequence = chat.path, chat.sequence
        fresh = stranger.post("Hello")
        assert fresh.status_code == 200 and fresh.json()["receipt"] is None


def test_a_failed_turn_is_marked_and_keeps_the_choice_available(planner, monkeypatch):
    client, fake, actions, use = planner
    target, draft = sample(client)
    action_id = review(client, target, draft)["action"]["id"]
    mock_check_in_models(fake)
    use(feeling)
    chat = Chat(client)
    chat.say("I've felt pretty low today")
    load = actions.load_mood_action
    monkeypatch.setattr(actions, "load_mood_action", lambda _: 1 / 0)
    offer = chat.reply["offer"]
    failed = chat.tap("log_mood")
    assert failed["failed"] and not failed["changed"] and failed["receipt"] is None
    monkeypatch.setattr(actions, "load_mood_action", load)
    retried = chat.tap("log_mood", offer)
    assert not retried["failed"] and "how would you rate your mood" in retried["message"]
    assert not actions.list_entries(action_id)


def test_a_summary_failure_never_reads_as_a_failed_save(planner, monkeypatch):
    client, fake, actions, use = planner
    target, draft = sample(client)
    action_id = review(client, target, draft)["action"]["id"]
    mock_check_in_models(fake)
    use(feeling)
    workspace = client.headers["X-Moodi-Workspace"]
    services = client.app.state.workspace_registry.services[workspace]
    monkeypatch.setattr(services.mood_preparation_service, "summarize", lambda *_, **__: 1 / 0)
    chat = Chat(client)
    chat.say("I've felt pretty low today")
    chat.tap("log_mood")
    chat.say("Eight out of ten")
    saved = chat.tap("save_as_is")
    (entry,) = actions.list_entries(action_id)
    assert entry.status == "confirmed"
    assert saved["changed"] and not saved["failed"]
    assert saved["receipt"]["entry_id"] == str(entry.id)
