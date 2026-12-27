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
from app.schemas.report_notes import ReportNoteSummary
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


def wave(client, url, message, previous=None, *, cancel=False):
    response = client.post(
        url,
        json={
            "message": message,
            "previous": previous,
            "cancel": cancel,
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
    monkeypatch.setattr(actions, "action_is_confirmed", lambda action: action.id == todo.id)
    for action in (activity, todo):
        actions._atomic_write(actions._action_path(action.id), action.model_dump(mode="json"))

    def choose(facts):
        if facts.get("pending_report"):
            return answer(
                "continue_wave_report",
                report={"actual_minutes": 12, "feelings_after": "more connected"},
            )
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
    assert result["waiting"] and result["can_skip"] and "To-do" in result["message"]
    assert actions.load_todo(todo.id).completed_at is None
    events = client.get(path).json()["events"]
    assert events[-1]["outcome"] == "wave_clarification_pending"
    assert not any(
        e["kind"] == "tool_call" and e["choice"] == "complete_wave_action" for e in events
    )
    assert "Call a friend" not in json.dumps(events)
    assert any(e["kind"] == "tool_call" and e["choice"] == "resolve_wave_match" for e in events)
    assert any(e["outcome"] == "wave_multiple_matches" and e["count"] == 2 for e in events)

    skipped = wave(client, path, "Don’t log it", "I called a friend", cancel=True)
    assert not skipped["changed"] and not skipped["waiting"]
    assert "unlogged" in skipped["message"]
    attempts = f"/api/actions/{activity.id}/activity-attempts"
    assert client.get(attempts).json()["attempts"] == []
    assert actions.load_todo(todo.id).completed_at is None

    path = f"/api/demo/agent/wave/{uuid4()}"
    wave(client, path, "I called a friend")
    result = wave(client, path, "The activity", "I called a friend")
    assert result["waiting"] and result["destination"] is None
    assert client.get(attempts).json()["attempts"] == []
    result = wave(client, path, "12 minutes. I felt more connected.", "I called a friend")
    assert result["waiting"] and result["draft"] and not result["changed"]
    assert client.get(attempts).json()["attempts"] == []
    result = wave(client, path, "Save it", "I called a friend")
    assert result["changed"] and not result["waiting"]
    assert actions.load_todo(todo.id).completed_at is None
    saved = client.get(attempts).json()["attempts"][0]
    assert saved["outcome"] == "completed"
    assert saved["actual_minutes"] == 12 and saved["feelings_after"] == "more connected"
    events = client.get(path).json()["events"]
    assert any(e["kind"] == "replan" for e in events)
    assert events[-1]["outcome"] == "wave_saved"

    todo_path = f"/api/demo/agent/wave/{uuid4()}"
    result = wave(client, todo_path, "I called a friend, the To-do")
    assert result["waiting"] and actions.load_todo(todo.id).completed_at is None
    result = wave(client, todo_path, "Just log it", "I called a friend, the To-do")
    assert result["changed"] and not result["waiting"]
    assert actions.load_todo(todo.id).completed_at

    duplicate = f"/api/demo/agent/wave/{uuid4()}"
    wave(client, duplicate, "The activity")
    response = wave(client, duplicate, "Just log it", "The activity")
    assert not response["waiting"] and not response["changed"]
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
            return answer(destinations[message][0], intent="request")
        if facts.get("pending_report"):
            return answer(
                "continue_wave_report",
                report={
                    "actual_minutes": 2.5,
                    "tension_before": 6,
                    "tension_after": 3,
                    "notes": "I reset my posture.",
                },
            )
        items = facts["observations"].get("actions")
        if items is None:
            return answer("read_wave_actions")
        if message == "What is pending?":
            return answer("show_wave_actions")
        kind = "practice" if message == "I practiced slow breathing" else "mood check-in"
        index = next(item["index"] for item in items if item["kind"] == kind)
        if kind == "practice":
            return answer(
                "complete_wave_action", matches=[index], outcome="completed", skip_details=True
            )
        return answer("log_wave_mood", mood_value=4, day_offset=0)

    mock_wave(fake, choose)
    parse = fake.responses.parse

    def summarize(**kwargs):
        if kwargs["text_format"] is ReportNoteSummary:
            assert kwargs["input"][1]["content"] == "I reset my posture."
            assert kwargs["store"] is False
            return SimpleNamespace(
                output_parsed=ReportNoteSummary(text="During the exercise, I reset my posture.")
            )
        return parse(**kwargs)

    fake.responses.parse = summarize

    def send(message):
        return wave(client, f"/api/demo/agent/wave/{uuid4()}", message)

    assert "your breathing practice" in send("What is pending?")["message"]
    path = f"/api/demo/agent/wave/{uuid4()}"
    first = wave(client, path, "I practiced slow breathing")
    assert first["waiting"] and first["destination"] is None and not first["changed"]
    attempts = f"/api/actions/{practice.id}/practice-attempts"
    assert not client.get(attempts).json()["attempts"]
    result = wave(
        client,
        path,
        "Two and a half minutes, tension 6 before and 3 after. I reset my posture.",
        "I practiced slow breathing",
    )
    assert result["draft"] and not client.get(attempts).json()["attempts"]
    result = wave(client, path, "Yes", "I practiced slow breathing")
    assert result["changed"] and result["destination"] is None
    saved = client.get(attempts).json()["attempts"][0]
    assert saved["outcome"] == "completed" and saved["actual_minutes"] == 2.5
    assert (saved["tension_before"], saved["tension_after"]) == (6, 3)
    assert saved["notes"] == "I reset my posture."
    assert saved["notes_summary"] == "During the exercise, I reset my posture."
    assert result["message"] == "I logged the practice as complete."
    assert result["receipt"]["actual_minutes"] == saved["actual_minutes"]
    events = client.get(path).json()["events"]
    assert any(event["outcome"] == "wave_practice_summarized" for event in events)
    assert saved["notes_summary"] not in json.dumps(events)
    mood_path = f"/api/demo/agent/wave/{uuid4()}"
    assert wave(client, mood_path, "Log my mood as four")["waiting"]
    assert wave(client, mood_path, "Skip", "Log my mood as four")["waiting"]
    assert wave(client, mood_path, "Save", "Log my mood as four")["changed"]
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
                intent="request",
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
    saved = actions.load_todo(todo.id).reminder
    assert saved.time == "14:00"
    receipt = result["receipt"]
    assert receipt["kind"] == "reminder" and receipt["action_id"] == str(todo.id)
    assert receipt["title"] == "Send the form" and receipt["time"] == saved.time
    assert receipt["entry_id"] is None and receipt["outcome"] is None
    when = f"{saved.date:%B} {saved.date.day} at 2:00 PM"
    assert result["message"] == f"I updated your reminder to {when}."


def test_wave_no_match_can_keep_talking_without_logging(guest):  # noqa: F811
    client, fake, _ = guest

    def choose(facts):
        if facts["message"] == "I just wanted to tell you":
            assert facts["previous_messages"] == "I called my sister"
            return answer("reply_wave", question="I’m glad you told me.")
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer("complete_wave_action")

    mock_wave(fake, choose)
    path = f"/api/demo/agent/wave/{uuid4()}"
    first = wave(client, path, "I called my sister")
    assert first["waiting"] and not first["changed"] and first["offer"]["kind"] == "note_consent"
    second = wave(client, path, "I just wanted to tell you", "I called my sister")
    assert second["message"] == "I’m glad you told me." and not second["changed"]
    events = client.get(path).json()["events"]
    assert any(event["outcome"] == "wave_no_match" for event in events)
    assert not any(event["outcome"] == "wave_saved" for event in events)


def test_wave_reuses_the_trace_and_context_after_a_completed_request(guest):  # noqa: F811
    client, fake, _ = guest
    history = [
        {"role": "user" if index % 2 == 0 else "assistant", "text": f"Message {index}"}
        for index in range(48)
    ]
    history += [
        {"role": "user", "text": "I walked for 12 minutes"},
        {"role": "assistant", "text": "Logged the walk."},
    ]

    def choose(facts):
        if facts["message"] == "Thanks":
            assert facts["history"] == []
            return answer("reply_wave", question="You’re welcome.")
        assert facts["history"] == history
        return answer("reply_wave", question="You said 12 minutes.")

    mock_wave(fake, choose)
    path = f"/api/demo/agent/wave/{uuid4()}"
    payload = {"time_zone": "Europe/Belgrade", "sequence": 1, "message": "Thanks"}
    assert client.post(path, json=payload).status_code == 200
    first = client.get(path).json()
    assert first["status"] == "completed"
    followup = payload | {"sequence": 2, "message": "How long was it?", "history": history}
    result = client.post(path, json=followup)
    assert (
        result.status_code == 200
        and result.json()["message"] == "You said: “I walked for 12 minutes”"
    )
    assert client.post(path, json=followup).status_code == 409
    assert client.post(path, json=followup | {"history": [*history, history[0]]}).status_code == 422
    second = client.get(path).json()
    assert second["run_id"] == first["run_id"] and second["revision"] > first["revision"]
    assert second["events"][: len(first["events"])] == first["events"]
    assert any(e["kind"] == "input" and e["count"] == 50 for e in second["events"])
    assert "I walked for 12 minutes" not in json.dumps(second)


def test_activity_card_starts_and_saves_the_report_in_chat(guest):  # noqa: F811
    client, fake, runner = guest
    activity = activity_action("specific")
    actions = runner.tools.actions
    actions._atomic_write(actions._action_path(activity.id), activity.model_dump(mode="json"))
    path = f"/api/demo/agent/wave/{uuid4()}"
    start = {
        "time_zone": "Europe/Belgrade",
        "sequence": 1,
        "message": "Open an activity check-in",
        "activity_action_id": str(activity.id),
    }
    opened = client.post(path, json=start)
    assert opened.status_code == 200
    first = opened.json()
    assert first["waiting"] and first["destination"] is None
    assert "How did your activity go?" in first["message"]
    attempts = f"/api/actions/{activity.id}/activity-attempts"
    assert not client.get(attempts).json()["attempts"]

    def decide(facts):
        assert facts["pending_report"]["kind"] == "activity"
        return answer(
            "continue_wave_report",
            outcome="completed",
            report={
                "actual_minutes": 12,
                "how_it_went": "We spoke quietly and I felt more connected.",
                "feelings_after": "more connected",
            },
        )

    mock_wave(fake, decide)
    parse = fake.responses.parse

    def respond(**kwargs):
        if kwargs["text_format"] is ReportNoteSummary:
            assert kwargs["input"][1]["content"] == "We spoke quietly and I felt more connected."
            assert kwargs["store"] is False
            return SimpleNamespace(
                output_parsed=ReportNoteSummary(text="They spoke quietly and felt more connected.")
            )
        return parse(**kwargs)

    fake.responses.parse = respond
    result = client.post(
        path,
        json={
            "time_zone": "Europe/Belgrade",
            "sequence": 2,
            "message": "12 minutes. We spoke quietly and I felt more connected.",
        },
    )
    assert result.status_code == 200 and result.json()["draft"]
    assert not client.get(attempts).json()["attempts"]
    result = client.post(
        path, json={"time_zone": "Europe/Belgrade", "sequence": 3, "message": "Looks right"}
    )
    assert result.status_code == 200
    assert result.json()["changed"] and result.json()["destination"] is None
    saved = client.get(attempts).json()["attempts"]
    assert len(saved) == 1 and saved[0]["actual_minutes"] == 12
    assert saved[0]["how_it_went"] == "We spoke quietly and I felt more connected."
    assert saved[0]["how_it_went_summary"] == "They spoke quietly and felt more connected."
    events = client.get(path).json()["events"]
    assert events[0]["outcome"] == "wave_activity_selected"
    assert any(event["outcome"] == "wave_saved" for event in events)
    assert any(event["outcome"] == "wave_activity_summarized" for event in events)
    assert "They spoke quietly" not in json.dumps(events)

    reopened = client.post(path, json=start | {"sequence": 4})
    assert reopened.status_code == 200
    assert not reopened.json()["waiting"] and "already logged" in reopened.json()["message"]


def test_wave_asks_before_recording_a_feeling_and_collects_scale_and_context(guest):  # noqa: F811
    from tests.test_agent import mock_check_in_models, review, sample

    client, fake, runner = guest
    target, draft = sample(client)
    action_id = review(client, target, draft)["action"]["id"]
    action = runner.tools.actions.list_actions()[0]
    assert str(action.id) == action_id
    mock_check_in_models(fake)

    def decide(facts):
        message = facts["message"]
        if facts["pending_mood"]:
            if message == "Yes":
                return answer("continue_wave_mood", mood_consent="yes")
            if message == "Eight out of ten":
                return answer("continue_wave_mood", mood_value=8)
            if message == "Eight out of twelve":
                return answer("continue_wave_mood", mood_value=8)
            if message == "I had a good talk with my sister.":
                return answer("continue_wave_mood", mood_context=message)
        if not facts["observations"]:
            return answer("read_wave_actions")
        # The model's guess of eight must not be saved as a rating from the word "great".
        return answer("log_wave_mood", matches=[0], mood_feeling="great", mood_value=8)

    mock_wave(fake, decide)
    declined = f"/api/demo/agent/wave/{uuid4()}"
    offered = wave(client, declined, "I felt great")
    assert "Would you like to record" in offered["message"] and offered["waiting"]
    assert not runner.tools.actions.list_entries(action.id)
    assert "leave it unlogged" in wave(client, declined, "No thanks", "I felt great")["message"]
    assert not runner.tools.actions.list_entries(action.id)

    path = f"/api/demo/agent/wave/{uuid4()}"
    wave(client, path, "I felt great")
    rating = wave(client, path, "Yes", "I felt great")
    assert rating["waiting"] and "whole day" in rating["message"] and "from 0" in rating["message"]
    other_scale = wave(client, path, "Eight out of twelve", "I felt great\nYes")
    assert other_scale["message"] == rating["message"] and other_scale["receipt"] is None
    assert not runner.tools.actions.list_entries(action.id)
    more = wave(client, path, "Eight out of ten", "I felt great\nYes")
    assert more["waiting"] and not more["changed"]
    assert more["draft"]["lines"][0] == {"label": "Mood", "value": "8/10"}
    assert not runner.tools.actions.list_entries(action.id)
    earlier = "I felt great\nYes\nEight out of ten"
    draft = wave(client, path, "I had a good talk with my sister.", earlier)
    assert draft["draft"]["lines"][-1]["value"] == "I had a good talk with my sister."
    assert not runner.tools.actions.list_entries(action.id)
    saved = wave(client, path, "Yes", earlier)
    assert saved["changed"] and saved["message"] == "I logged today’s mood as 8/10."
    (entry,) = runner.tools.actions.list_entries(action.id)
    assert entry.status == "confirmed" and entry.values.mood_value == 8
    assert entry.values.custom_feeling == "great"
    assert entry.values.context == "I had a good talk with my sister."
    assert entry.ai_summary.status == "ready"
    events = client.get(path).json()["events"]
    assert any(event["choice"] == "save_wave_mood" for event in events)
    assert any(event["choice"] == "summarize_entry" for event in events)
    assert "sister" not in json.dumps(events)


def test_wave_label_check_in_uses_the_users_words_without_requesting_a_number(guest):  # noqa: F811
    from tests.test_agent import review, sample

    client, fake, runner = guest
    fake.prior_label_scale = True
    target, draft = sample(client)
    review(client, target, draft)
    (action,) = runner.tools.actions.list_actions()

    def decide(facts):
        if facts["pending_mood"]:
            return answer("continue_wave_mood", mood_consent="yes", mood_label="relieved")
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer("log_wave_mood", matches=[0])

    mock_wave(fake, decide)
    path = f"/api/demo/agent/wave/{uuid4()}"
    assert wave(client, path, "I felt relieved today")["waiting"]
    details = wave(client, path, "Yes, relieved", "I felt relieved today")
    assert details["waiting"] and "from 0" not in details["message"]
    assert details["draft"]["lines"] == [{"label": "Mood", "value": "relieved"}]
    assert wave(client, path, "Save it", "I felt relieved today\nYes, relieved")["changed"]
    (entry,) = runner.tools.actions.list_entries(action.id)
    assert entry.values.mood_label == "relieved" and entry.values.mood_value is None


def test_wave_archives_after_five_idle_minutes_without_losing_transcript(guest, monkeypatch):  # noqa: F811
    from datetime import timedelta

    from app.services import wave_agent

    client, fake, runner = guest
    current = datetime(2026, 9, 21, 12, tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current.astimezone(tz)

    monkeypatch.setattr(wave_agent, "datetime", Clock)
    mock_wave(fake, lambda facts: answer("reply_wave", question="Thanks for telling me."))
    run_id = uuid4()
    path = f"/api/demo/agent/wave/{run_id}"
    payload = {"time_zone": "Europe/Belgrade", "sequence": 1, "message": "I tried a new route."}
    first = client.post(path, json=payload)
    assert first.status_code == 200
    assert datetime.fromisoformat(first.json()["archive_after"]) == current + timedelta(minutes=5)

    current += timedelta(minutes=4, seconds=59)
    second = client.post(path, json=payload | {"sequence": 2, "message": "I took a short walk."})
    assert second.status_code == 200
    assert datetime.fromisoformat(second.json()["archive_after"]) == current + timedelta(minutes=5)

    current += timedelta(minutes=5)
    retired = client.post(path, json=payload | {"sequence": 3, "message": "This needs a new chat."})
    assert retired.status_code == 409
    assert retired.json()["detail"] == {"code": "wave_chat_archived"}
    stored = runner._read(run_id)
    assert stored.wave_archive_after == current
    assert [(item.role, item.text) for item in stored.wave_transcript] == [
        ("user", "I tried a new route."),
        ("assistant", "Thanks for telling me."),
        ("user", "I took a short walk."),
        ("assistant", "Thanks for telling me."),
    ]
    assert "short walk" not in client.get(path).text

    fresh = client.post(f"/api/wave/{uuid4()}", json={**payload, "message": "New chat"})
    assert fresh.status_code == 200


def test_wave_keeps_messages_older_than_the_model_context_window(guest):  # noqa: F811
    client, fake, runner = guest
    mock_wave(fake, lambda facts: answer("reply_wave", question="I hear you."))
    run_id = uuid4()
    for sequence in range(1, 27):
        result = client.post(
            f"/api/wave/{run_id}",
            json={
                "time_zone": "Europe/Belgrade",
                "sequence": sequence,
                "message": f"Message {sequence}",
            },
        )
        assert result.status_code == 200
    transcript = runner._read(run_id).wave_transcript
    assert len(transcript) == 52
    assert transcript[0].text == "Message 1" and transcript[-2].text == "Message 26"
