import json
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi.testclient import TestClient

from app.schemas.actions import (
    PracticeAction,
    PracticeActionSettings,
    TodoAction,
    TodoActionSettings,
)
from app.schemas.wave import WaveDecision
from tests.test_activity_attempts import action as activity_action
from tests.test_agent import guest, open_check_in  # noqa: F401
from tests.test_workspaces import ORIGIN, open_workspace


def answer(choice, **overrides):
    return WaveDecision.model_validate(
        {
            "choice": choice,
            "matches": [],
            "outcome": None,
            "activity": None,
            "mood_value": None,
            "mood_label": None,
            "day_offset": None,
            "time": None,
            "question": None,
            **overrides,
        }
    )


def mock_wave(fake, choose):
    parse = fake.responses.parse

    def dispatch(**kwargs):
        if kwargs["text_format"] is not WaveDecision:
            return parse(**kwargs)
        assert kwargs["store"] is False
        return SimpleNamespace(output_parsed=choose(json.loads(kwargs["input"][1]["content"])))

    fake.responses.parse = dispatch


def wave(client, url, message, previous=None):
    response = client.post(
        url,
        json={
            "message": message,
            "previous": previous,
            "time_zone": "Europe/Belgrade",
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_wave_disambiguates_and_saves_only_the_selected_action(guest, monkeypatch):  # noqa: F811
    client, fake, runner = guest
    actions = runner.tools.actions
    activity = activity_action("specific")
    todo = TodoAction(
        id=uuid4(),
        type="todo",
        state="active",
        recording_id=activity.recording_id,
        transcript_version="source",
        candidate_id="C2",
        source_ids=["S1"],
        source_excerpt="Call a friend",
        title="Call a friend",
        agreed_timing=None,
        settings=TodoActionSettings(exact_task="Call a friend", due_date=None),
        created_at=datetime.now(UTC),
        revision=1,
    )
    monkeypatch.setattr(actions, "_todo_is_approved", lambda _: True)
    for action in (activity, todo):
        actions._atomic_write(actions._action_path(action.id), action.model_dump(mode="json"))

    def choose(facts):
        if "actions" not in facts["observations"]:
            return answer("read_wave_actions")
        picks = facts["observations"]["actions"]
        # Even a planner that omits the activity gets caught by the same-name check.
        kind = "activity" if facts["message"] == "The activity" else "To-do"
        index = next(item["index"] for item in picks if item["kind"] == kind)
        return answer("complete_wave_action", matches=[index], outcome="completed")

    mock_wave(fake, choose)
    path = f"/api/demo/agent/wave/{uuid4()}"
    result = wave(client, path, "I called a friend")
    assert result["waiting"] and "To-do" in result["message"]
    assert actions.load_todo(todo.id).completed_at is None
    events = client.get(path).json()["events"]
    assert events[-1]["outcome"] == "wave_clarification_pending"
    assert not any(
        e["kind"] == "tool_call" and e["choice"] == "complete_wave_action" for e in events
    )
    assert "Call a friend" not in json.dumps(events)

    result = wave(client, path, "The activity", "I called a friend")
    assert result["changed"] and not result["waiting"]
    assert actions.load_todo(todo.id).completed_at is None
    attempts = f"/api/actions/{activity.id}/activity-attempts"
    assert client.get(attempts).json()["attempts"][0]["outcome"] == "completed"
    events = client.get(path).json()["events"]
    assert any(e["kind"] == "replan" for e in events)
    assert events[-1]["outcome"] == "wave_saved"

    result = wave(client, f"/api/demo/agent/wave/{uuid4()}", "I called a friend, the To-do")
    assert result["changed"] and not result["waiting"]
    assert actions.load_todo(todo.id).completed_at

    duplicate = wave(client, f"/api/demo/agent/wave/{uuid4()}", "The activity")
    assert not duplicate["waiting"] and not duplicate["changed"]
    assert len(client.get(attempts).json()["attempts"]) == 1
    with closing(TestClient(client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as other:
        open_workspace(other)
        assert other.get(path).json() is None


def test_wave_practice_mood_and_navigation(guest):  # noqa: F811
    client, fake, runner = guest
    _, mood, *_ = open_check_in(client, fake)
    actions = runner.tools.actions
    practice = PracticeAction(
        id=uuid4(),
        type="practise_relaxation_breathing",
        state="active",
        recording_id=mood["recording_id"],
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
    actions._atomic_write(actions._action_path(practice.id), practice.model_dump(mode="json"))
    destinations = {
        "Record a session": ("open_wave_recording", "recording"),
        "Review the session": ("open_wave_review", "review"),
        "Prepare my next session": ("open_wave_brief", "brief"),
        "Show reminders": ("open_wave_reminders", "reminders"),
    }

    def choose(facts):
        message = facts["message"]
        if message in destinations:
            return answer(destinations[message][0])
        items = facts["observations"].get("actions")
        if items is None:
            return answer("read_wave_actions")
        if message == "What is pending?":
            return answer("show_wave_actions")
        kind = "practice" if message == "I practiced slow breathing" else "mood check-in"
        index = next(item["index"] for item in items if item["kind"] == kind)
        if kind == "practice":
            return answer("complete_wave_action", matches=[index], outcome="completed")
        return answer("log_wave_mood", mood_value=4, day_offset=0)

    mock_wave(fake, choose)

    def send(message):
        return wave(client, f"/api/demo/agent/wave/{uuid4()}", message)

    assert "Slow breathing" in send("What is pending?")["message"]
    assert send("I practiced slow breathing")["changed"]
    assert (
        client.get(f"/api/actions/{practice.id}/practice-attempts").json()["attempts"][0]["outcome"]
        == "completed"
    )
    assert send("Log my mood as four")["changed"]
    entries = actions.list_entries(actions.load_mood_action(mood["id"]).id)
    assert entries[0].status == "confirmed" and entries[0].values.mood_value == 4
    for request, (_, destination) in destinations.items():
        assert send(request)["destination"] == destination


def test_wave_schedules_a_clear_todo_reminder(guest, monkeypatch):  # noqa: F811
    client, fake, runner = guest
    key = client.headers["X-Moodi-Workspace"]
    services = client.app.state.workspace_registry.services[key]
    monkeypatch.setattr(services.todo_reminder_service, "enabled", True)
    actions = runner.tools.actions
    todo = TodoAction(
        id=uuid4(),
        type="todo",
        state="active",
        recording_id=uuid4(),
        transcript_version="source",
        candidate_id="C1",
        source_ids=["S1"],
        source_excerpt="Send the form",
        agreed_timing=None,
        settings=TodoActionSettings(exact_task="Send the form", due_date=None),
        created_at=datetime.now(UTC),
        revision=1,
    )
    monkeypatch.setattr(actions, "_todo_is_approved", lambda _: True)
    monkeypatch.setattr(actions, "action_is_confirmed", lambda _: True)
    actions._atomic_write(actions._action_path(todo.id), todo.model_dump(mode="json"))
    mock_wave(
        fake,
        lambda facts: (
            answer(
                "update_wave_reminder",
                matches=[0],
                time="14:00",
                day_offset=1,
            )
            if facts["observations"]
            else answer("read_wave_reminders")
        ),
    )

    result = wave(
        client, f"/api/demo/agent/wave/{uuid4()}", "Remind me to send the form tomorrow at 2pm"
    )
    assert result["changed"] and not result["waiting"]
    assert actions.load_todo(todo.id).reminder.time == "14:00"
