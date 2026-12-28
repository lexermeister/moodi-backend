from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.pre_session_insights import GeneratedPreSessionBrief
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.test_action_review_reminders import use_clock
from tests.test_action_schedule import local_clock, review_schedule, save
from tests.test_private import auth_response, bearer, private_settings
from tests.test_session_insights import FakeOpenAIClient
from tests.test_therapist_reviews import confirm_plan, create_sample, guest, guest_app, read
from tests.test_todo_actions import todo_client
from tests.test_wave_agent import answer, mock_wave, wave
from tests.test_workspaces import open_workspace

# These checks use an agreed walk and an agreed note.
pytestmark = pytest.mark.usefixtures("walk_session")


def outcome_request(action, day, outcome, *, recurring=False, note=None, previous=None):
    return {
        "outcome": outcome,
        "relevant_date": day.isoformat(),
        "occurrence_date": day.isoformat() if recurring else None,
        "time_zone": "UTC",
        "note": note,
        "expected_revision": action["revision"],
        "expected_outcome_id": previous,
    }


def test_one_off_outcome_uses_actual_date_and_preserves_one_tap_completion(recordings_dir):
    settings = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(settings, FakeOpenAIClient())) as client:
        path, confirmation, context, day, action = review_schedule(
            client, "todo", schedule_fields={"alert": "before_day", "date_only_time": "09:00"}
        )
        actual_day = day - timedelta(days=1)
        now = local_clock(actual_day, 9)
        state = client.app.state
        use_clock(state, lambda: now)
        for outcome in ("partly_completed", "completed"):
            response = client.put(
                path + "/outcome", json=outcome_request(action, actual_day, outcome)
            )
            assert response.status_code == 409
            assert response.json()["detail"] == "Confirm this To-do before logging an outcome."
        assert read(client.get(path)) == action
        client.put(confirmation, json=context).raise_for_status()
        state.reminder_scheduler.tick()
        assert client.get("/reminders").json()["reminders"]
        assert (
            client.put(
                path + "/outcome", json=outcome_request(action, day, "completed")
            ).status_code
            == 409
        )
        payload = outcome_request(action, actual_day, "skipped")
        skipped = read(client.put(path + "/outcome", json=payload))
        assert skipped["completed_at"] is None
        assert skipped["revision"] == action["revision"]
        assert skipped["outcomes"][0]["note"] is None
        assert read(client.put(path + "/outcome", json=payload)) == skipped
        assert client.get("/reminders").json()["reminders"]

        completed = read(client.put(path + "/completion"))
        assert completed["revision"] == action["revision"] + 1
        assert completed["completed_at"] == completed["outcomes"][1]["recorded_at"]
        assert [item["outcome"] for item in completed["outcomes"]] == ["skipped", "completed"]
        assert read(client.put(path + "/completion")) == completed
        assert client.get("/reminders").json()["reminders"] == []


def test_legacy_one_off_completion_still_accepts_an_individually_reviewed_todo(recordings_dir):
    settings = Settings(recordings_dir=recordings_dir, openai_api_key="mock")
    with TestClient(create_app(settings, FakeOpenAIClient())) as client:
        path, confirmation, context, day, action = review_schedule(
            client, "todo", schedule_fields={"alert": "off"}
        )
        legacy = read(
            client.put(confirmation.split("?")[0], json={**context, "confirm_empty": True})
        )
        assert legacy["action_ids"] == []
        use_clock(client.app.state, lambda: local_clock(day, 12))
        assert (
            client.put(
                path + "/outcome", json=outcome_request(action, day, "completed")
            ).status_code
            == 409
        )
        completed = read(client.put(path + "/completion"))
        assert completed["completed_at"]
        assert "outcomes" not in completed
        assert read(client.put(path + "/completion")) == completed
        assert read(client.get(path + "/action-schedule"))["confirmed"] is False


def test_repeating_outcomes_validate_date_and_conflicts_and_keep_history(recordings_dir):
    settings = Settings(
        recordings_dir=recordings_dir, openai_api_key="mock", mood_reminders_enabled=True
    )
    with TestClient(create_app(settings, FakeOpenAIClient())) as client:
        path, confirmation, context, day, action = review_schedule(
            client,
            "todo",
            schedule_fields={"repeat": "weekly", "time": "00:15", "alert": "before_60"},
        )
        now = local_clock(day - timedelta(days=1), 23, 15)
        state = client.app.state
        use_clock(state, lambda: now)
        endpoint = path + "/outcome"
        payload = outcome_request(action, day, "partly_completed", recurring=True)
        assert client.put(endpoint, json=payload).status_code == 409
        client.put(confirmation, json=context).raise_for_status()
        assert client.put(endpoint, json=payload).status_code == 409
        state.reminder_scheduler.tick()
        [reminder] = client.get("/reminders").json()["reminders"]
        assert reminder["card"]["local_date"] == day.isoformat()
        first_note = "  I drafted it.\nI’ll send it later.  "
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(
                    lambda note: client.put(endpoint, json=payload | {"note": note}),
                    (first_note, "I drafted a version."),
                )
            )
        assert sorted(response.status_code for response in results) == [200, 409]
        partial = next(response.json() for response in results if response.is_success)
        [entry] = partial["outcomes"]
        assert entry["note"] in (first_note, "I drafted a version.")
        assert partial["schedule"] == action["schedule"]
        assert partial.get("occurrence_completions", []) == []
        assert client.get("/reminders").json()["reminders"] == [reminder]
        assert read(client.put(endpoint, json=payload | {"note": entry["note"]})) == partial

        now = local_clock(day + timedelta(days=1), 12)
        for outside in (day + timedelta(days=1), day + timedelta(days=7)):
            invalid = outcome_request(action, outside, "completed", recurring=True)
            assert client.put(endpoint, json=invalid).status_code == 409
        edited = save(client, path, partial, alert="off", repeat="daily")
        completion = outcome_request(
            partial, day, "completed", recurring=True, previous=entry["id"]
        )
        assert client.put(endpoint, json=completion).status_code == 409
        completed = read(
            client.put(endpoint, json=completion | {"expected_revision": edited["revision"]})
        )
        assert completed["outcomes"][0] == entry
        assert completed["completed_at"] is None
        assert completed["occurrence_completions"][0]["local_date"] == day.isoformat()

        today = day + timedelta(days=1)
        next_completion = outcome_request(completed, today, "completed", recurring=True)
        second = read(client.put(endpoint, json=next_completion))
        assert len(second["occurrence_completions"]) == 2
        assert read(client.put(endpoint, json=next_completion)) == second
        assert read(client.put(f"{path}/completion/{today}")) == second


def test_outcomes_are_owner_scoped_and_update_report_facts_and_cache(tmp_path):
    app = guest_app(tmp_path)
    with guest(app) as patient, guest(app) as other:
        workspace = open_workspace(patient)
        open_workspace(other)
        base, draft = create_sample(patient)
        _, todo = confirm_plan(patient, base, draft)
        path = f"/api/actions/{todo['id']}"
        request = {"recording_id": base.rsplit("/", 1)[-1], "time_zone": "UTC"}
        now = datetime.now(UTC)
        calls = []

        def generate(_, prompt, data):
            calls.append(data["evidence"])
            assert "a to-do (notes)" in prompt
            outcomes = [item for item in data["evidence"] if item["kind"] == "todo_outcome"]
            return GeneratedPreSessionBrief.model_validate(
                {
                    "sections": [
                        {
                            "key": "since_last_session",
                            "text": "You shared an update about the work task.",
                            "evidence_ids": [item["id"] for item in outcomes],
                        }
                    ]
                    if outcomes
                    else [],
                }
            )

        with app.state.workspace_registry.use_active(workspace) as services:
            services.pre_session_insights_service.generator = SimpleNamespace(
                generate=generate, model="fictional"
            )
            use_clock(services, lambda: now)
        report = "/api/pre-session-insights"
        first = read(patient.post(report, json=request))
        note = "Jotted down the request, still need to check it."
        partial = outcome_request(todo, now.date(), "partly_completed", note=note)
        assert other.put(path + "/outcome", json=partial).status_code == 404
        saved = read(patient.put(path + "/outcome", json=partial))
        assert note not in other.get("/api/actions?include_todos=true").text
        assert read(patient.get(report, params=request)) is None
        regenerated = read(patient.post(report, json=request))
        assert regenerated["brief_id"] != first["brief_id"]
        [evidence] = [item for item in calls[-1] if item["kind"] == "todo_outcome"]
        assert evidence["notes"] == note and evidence["date"] == now.date().isoformat()
        assert evidence["id"] == f"todo-outcome:{saved['outcomes'][0]['id']}"
        action_facts = next(row for row in regenerated["facts"]["actions"] if row["kind"] == "todo")
        assert action_facts["records"] == [
            {
                "outcome": "partly_completed",
                "day": now.date().isoformat(),
                "reported_date_only": False,
                "note": note,
            }
        ]
        assert read(patient.put(path + "/outcome", json=partial)) == saved
        assert read(patient.post(report, json=request)) == regenerated
        assert len(calls) == 1

        completion = outcome_request(
            todo, now.date(), "completed", previous=saved["outcomes"][0]["id"]
        )
        read(patient.put(path + "/outcome", json=completion))
        final = read(patient.post(report, json=request))
        action_facts = next(row for row in final["facts"]["actions"] if row["kind"] == "todo")
        assert [row["outcome"] for row in action_facts["records"]] == ["completed"]
        assert [item["kind"] for item in calls[-1] if item["kind"].startswith("todo")] == [
            "todo_outcome",
            "todo_outcome",
        ]
        assert len({item["id"] for item in calls[-1]}) == len(calls[-1])


def test_wave_resolves_recurring_local_date_and_never_reuses_completion(tmp_path):
    app = guest_app(tmp_path, agent_inspector_enabled=True)
    with guest(app) as client:
        workspace = open_workspace(client)
        base, draft = create_sample(client)
        _, todo = confirm_plan(client, base, draft)
        path = f"/api/actions/{todo['id']}"
        # In Los Angeles this is still Friday, while a Belgrade caller sees Saturday.
        now = datetime(2027, 2, 6, 0, 30, tzinfo=UTC)
        todo = read(
            client.put(
                path + "/action-schedule",
                json={
                    "expected_revision": todo["revision"],
                    "schedule": {
                        "repeat": "weekdays",
                        "date": "2027-02-01",
                        "time_zone": "America/Los_Angeles",
                    },
                },
            )
        )["action"]
        with app.state.workspace_registry.use_active(workspace) as services:
            use_clock(services, lambda: now)
            provider = services.agent_runner.planner.client

        def choose(facts):
            message = facts["message"]
            if message == "I’ll do it next week":
                return answer("reply_wave", question="Thanks for sharing your plan.")
            if facts["pending_report"]:
                return answer("continue_wave_report", report={"notes": "I wrote the first line."})
            if not facts["observations"]:
                return answer("read_wave_actions")
            item = next(
                item for item in facts["observations"]["actions"] if item["kind"] == "To-do"
            )
            assert item["repeat"] == "Weekdays"
            if message == "What’s open?":
                return answer("show_wave_actions")
            if message == "I finished it with a race":
                current = read(client.get(path))
                partial = outcome_request(
                    todo,
                    now.date() - timedelta(days=1),
                    "skipped",
                    recurring=True,
                    previous=current["outcomes"][-1]["id"],
                )
                read(client.put(path + "/outcome", json=partial))
            return answer(
                "complete_wave_action",
                matches=[item["index"]],
                outcome="partly_completed" if message == "I did part of it" else "completed",
                day_offset=1 if message == "Tomorrow" else None,
            )

        mock_wave(provider, choose)

        def new_run():
            return f"/api/wave/{uuid4()}"

        assert not wave(client, new_run(), "I’ll do it next week")["changed"]
        assert wave(client, new_run(), "Tomorrow")["waiting"]
        assert "outcomes" not in read(client.get(path))

        partial_run = new_run()
        assert wave(client, partial_run, "I did part of it")["waiting"]
        assert (
            wave(client, partial_run, "please don't log it", "I did part of it")["changed"] is False
        )
        assert "outcomes" not in read(client.get(path))

        partial_run = new_run()
        assert wave(client, partial_run, "I did part of it")["waiting"]
        assert wave(client, partial_run, "That does not sound right.", "I did part of it")[
            "waiting"
        ]
        assert "outcomes" not in read(client.get(path))
        assert wave(client, partial_run, "I wrote the first line.", "I did part of it")["waiting"]
        assert "outcomes" not in read(client.get(path))
        assert wave(client, partial_run, "Yes", "I did part of it")["changed"]
        [partial] = read(client.get(path))["outcomes"]
        assert (
            partial["relevant_date"] == "2027-02-05"
            and partial["note"] == "I wrote the first line."
        )

        raced = new_run()
        assert wave(client, raced, "I finished it with a race")["waiting"]
        stale = wave(client, raced, "Save it", "I finished it with a race")
        assert not stale["changed"] and "changed" in stale["message"]
        assert [entry["outcome"] for entry in read(client.get(path))["outcomes"]] == [
            "partly_completed",
            "skipped",
        ]
        finished = new_run()
        assert wave(client, finished, "I finished it")["waiting"]
        assert wave(client, finished, "Save it", "I finished it")["changed"]
        repeated = wave(client, new_run(), "I finished it")
        assert not repeated["changed"] and "already" in repeated["message"]
        now += timedelta(days=1)
        assert wave(client, new_run(), "I finished it")["waiting"]
        now += timedelta(days=2)
        assert todo["title"] in wave(client, new_run(), "What’s open?")["message"]
        finished = new_run()
        assert wave(client, finished, "I finished it")["waiting"]
        assert wave(client, finished, "Save it", "I finished it")["changed"]
        saved = read(client.get(path))
        assert [entry["local_date"] for entry in saved["occurrence_completions"]] == [
            "2027-02-05",
            "2027-02-08",
        ]
        assert saved["completed_at"] is None


def test_private_todo_notes_survive_account_return_and_are_invisible_to_other_accounts(tmp_path):
    provider = todo_client()

    def choose(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        [item] = facts["observations"]["actions"]
        return answer("complete_wave_action", matches=[item["index"]], outcome="completed")

    mock_wave(provider, choose)
    app = create_app_with_mocked_transcription(
        private_settings(tmp_path, wave_agent_enabled=True),
        provider,
        auth_transport=httpx.MockTransport(auth_response),
    )
    with TestClient(app, headers=bearer()) as client:
        uploaded = read(
            client.post(
                "/private-api/recordings", files={"file": ("sample.wav", b"fictional", "audio/wav")}
            ),
            201,
        )
        base = f"/private-api/recordings/{uploaded['id']}"
        read(client.post(base + "/transcription"))
        draft = read(client.post(base + "/insights?include_todos=true", json={}))
        task = next(item for item in draft["result"]["action_candidates"] if item["type"] == "todo")
        context = {"draft_id": draft["draft_id"], "source_version": draft["source_version"]}
        action = read(
            client.put(
                base + f"/action-candidates/{task['id']}/review",
                json={
                    **context,
                    "disposition": "activate",
                    "settings": {"exact_task": task["exact_task"], "due_date": None},
                },
            )
        )["action"]
        url = f"/private-api/actions/{action['id']}"
        note = "Fictional account A note."
        payload = outcome_request(action, datetime.now(UTC).date(), "skipped", note=note)
        assert client.put(url + "/outcome", json=payload, headers=bearer("B")).status_code == 404
        reply = wave(client, f"/private-api/wave/{uuid4()}", "I finished the to-do.")
        assert not reply["changed"] and not reply["waiting"]
        assert "confirm" in reply["message"].lower()
        assert read(client.get(url)) == action
        for candidate in draft["result"]["action_candidates"]:
            if candidate["id"] != task["id"]:
                read(
                    client.put(
                        base + f"/action-candidates/{candidate['id']}/review",
                        json={**context, "disposition": "reject", "settings": None},
                    )
                )
        confirmation = read(
            client.put(base + "/actions/confirmation?include_todos=true", json=context)
        )
        assert confirmation["action_ids"] == [action["id"]]
        read(client.put(url + "/outcome", json=payload))
        assert client.get(url, headers=bearer("B")).status_code == 404
        run = f"/private-api/wave/{uuid4()}"
        assert wave(client, run, "I finished the to-do.")["draft"]
        reply = wave(client, run, "Save it", "I finished the to-do.")
        assert reply["changed"] and reply["archive_after"]
        returned = read(client.get(url, headers=bearer("new-A")))
        assert returned["completed_at"] and returned["outcomes"][0]["note"] == note
        assert returned["outcomes"][1]["outcome"] == "completed"
        assert (
            note
            not in client.get("/private-api/actions?include_todos=true", headers=bearer("B")).text
        )
