import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.mood_preparation import GeneratedMoodOpening
from app.schemas.session_insights import (
    TODO_POINT_LENGTH,
    SessionInsightsResult,
    TodoCandidate,
    TodoWording,
    TodoWordingResult,
)
from app.services import demo_transcripts
from app.services.actions import ActionStorageError
from app.services.session_insights import SessionInsightsService
from tests.test_mood_setup import setup_request
from tests.test_session_insights import FakeOpenAIClient, configured_client, upload_recording

MEETING = "I'll schedule a meeting with my manager by Friday."
FORM = "I'll send the form."


def todo_client(*, timing: str = "by Friday") -> FakeOpenAIClient:
    fake = FakeOpenAIClient(record_mood_candidate=True)
    parse = fake.responses.parse
    fake.transcriptions.create = lambda **_: SimpleNamespace(
        text=f"What will you do? I want to understand my anxiety. {MEETING} {FORM}",
        segments=[
            SimpleNamespace(speaker="a", text="What will you do?"),
            SimpleNamespace(speaker="b", text="I want to understand my anxiety."),
            SimpleNamespace(speaker="a", text="Is there anything else to do?"),
            SimpleNamespace(speaker="b", text=f"{MEETING} {FORM}"),
        ],
        languages=[SimpleNamespace(code="en")],
    )

    def parse_todos(**kwargs):
        if kwargs["text_format"] is GeneratedMoodOpening:
            return SimpleNamespace(
                output_parsed=GeneratedMoodOpening(
                    introduction="Take a moment to think back over your day.",
                    reflection_prompt=None,
                    source_ids=[],
                )
            )
        if kwargs["text_format"] is TodoWordingResult:
            return SimpleNamespace(output_parsed=None)
        response = parse(**kwargs)
        if kwargs["text_format"] is SessionInsightsResult:
            meeting = TodoCandidate(
                id="C2",
                type="todo",
                state="review_ready",
                actor="client",
                title="Schedule manager meeting",
                exact_task="Schedule a meeting with my manager",
                timing=timing,
                source_excerpt=MEETING,
                source_ids=["S4"],
            )
            form = meeting.model_copy(
                update={
                    "id": "C3",
                    "title": "Send the form",
                    "exact_task": "Send the form",
                    "timing": None,
                    "source_excerpt": FORM,
                }
            )
            if fake.responses.insights_call_count > 1:
                meeting, form = (
                    meeting.model_copy(update={"id": "C3"}),
                    form.model_copy(update={"id": "C2"}),
                )
            duplicate = meeting.model_copy(update={"id": "C4"})
            response.output_parsed.action_candidates.extend([meeting, form, duplicate])
            response.output_parsed.sections[0].bullets[0].candidate_ids = ["C1", "C2", "C3", "C4"]
        return response

    fake.responses.parse = parse_todos
    return fake


def review_context(draft: dict) -> dict:
    return {key: draft[key] for key in ("draft_id", "source_version")}


@pytest.mark.parametrize("demo", [False, True], ids=["upload", "demo"])
def test_todos_share_session_review_and_remain_approved_after_completion(
    recordings_dir: Path, monkeypatch: pytest.MonkeyPatch, demo: bool
):
    with configured_client(recordings_dir, todo_client()) as client:
        if demo:
            monkeypatch.setattr(demo_transcripts, "_FIXTURES", recordings_dir)
            (recordings_dir / "low-mood.txt").write_text(
                "Therapist: What will you do?\n"
                "Maya: I want to understand my anxiety.\n"
                f"Therapist: Is there anything else to do?\nMaya: {MEETING} {FORM}\n"
            )
            prepared = client.post("/demo/transcripts", json={"case": "low-mood"})
            assert prepared.status_code == 201, prepared.text
            base = f"/recordings/{prepared.json()['recording_id']}"
        else:
            recording = upload_recording(client)
            base = f"/recordings/{recording['id']}"
            assert client.post(f"{base}/transcription").status_code == 200
        insights = f"{base}/insights?include_todos=true"
        first = client.post(insights, json={"session_date": "2026-12-09"})
        assert first.status_code == 200, first.text
        draft = first.json()
        candidates = draft["result"]["action_candidates"]
        assert [item["type"] for item in candidates] == ["record_mood", "todo", "todo"]
        assert candidates[1]["timing"] == "by Friday"
        assert candidates[1]["title"] == "Schedule manager meeting"
        assert candidates[1]["exact_task"] == "Schedule a meeting with my manager"
        assert candidates[2]["timing"] is None
        assert draft["result"]["sections"][0]["bullets"][0]["candidate_ids"] == ["C1", "C2", "C3"]

        legacy = client.post(f"{base}/insights", json={"session_date": "2026-12-09"}).json()
        assert legacy["draft_id"] == draft["draft_id"]
        assert [item["type"] for item in legacy["result"]["action_candidates"]] == ["record_mood"]
        assert legacy["result"]["sections"][0]["bullets"][0]["candidate_ids"] == ["C1"]

        review_url = f"{base}/action-candidates"
        confirmation_url = f"{base}/actions/confirmation"
        full_confirmation = f"{confirmation_url}?include_todos=true"
        context = review_context(draft)
        mood = client.put(f"{review_url}/C1/review", json=setup_request(draft, ["mood"]))
        assert mood.status_code == 200
        assert client.put(confirmation_url, json=context).json()["candidate_ids"] == ["C1"]
        assert client.put(full_confirmation, json=context).status_code == 422

        approve = {
            **context,
            "disposition": "activate",
            "settings": {
                "title": "Book a work check-in",
                "exact_task": "Ask my manager for a time to discuss next week's schedule.",
                "due_date": "2026-12-11",
            },
        }
        assert (
            client.put(
                f"{review_url}/C2/review",
                json={**approve, "settings": {**approve["settings"], "due_date": "2026-02-30"}},
            ).status_code
            == 422
        )
        added = client.put(f"{review_url}/C2/review", json=approve)
        assert added.status_code == 200, added.text
        action = added.json()["action"]
        assert action["title"] == approve["settings"]["title"]
        assert action["settings"]["exact_task"] == approve["settings"]["exact_task"]
        assert action["source_excerpt"] == candidates[1]["source_excerpt"]
        assert action["source_ids"] == candidates[1]["source_ids"]
        assert client.post(insights, json={"session_date": "2026-12-09"}).json() == draft
        assert action["settings"]["due_date"] == "2026-12-11"
        assert action["agreed_timing"] == "by Friday"
        assert client.put(f"{review_url}/C2/review", json=approve).json() == added.json()
        assert (
            client.put(
                f"{review_url}/C3/review",
                json={**context, "disposition": "reject", "settings": None},
            ).json()["disposition"]
            == "rejected"
        )
        confirmed = client.put(full_confirmation, json=context)
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["candidate_ids"] == ["C1", "C2", "C3"]
        assert client.get(confirmation_url).json()["candidate_ids"] == ["C1"]

        assert [a["type"] for a in client.get("/actions").json()["actions"]] == ["record_mood"]
        listed = client.get("/actions?include_todos=true").json()["actions"]
        assert [a["id"] for a in listed if a["type"] == "todo"] == [action["id"]]

        entries_url = f"/actions/{mood.json()['action']['id']}/entries"
        entry = client.post(f"{entries_url}/today", json={"time_zone": "UTC", "adaptive": True})
        assert entry.status_code == 200, entry.text
        prepared = client.post(f"{entries_url}/{entry.json()['id']}/prepare")
        assert prepared.status_code == 200, prepared.text
        assert prepared.json()["ai_preparation"]["status"] == "ready"

        completion_url = f"/actions/{action['id']}/completion"
        completed = client.put(completion_url)
        assert completed.status_code == 200, completed.text
        assert completed.json()["completed_at"]
        assert completed.json()["revision"] == 2
        assert client.put(completion_url).json() == completed.json()
        assert client.get(full_confirmation).json() == confirmed.json()
        assert client.get(f"{review_url}/C2/resolution").json()["status"] == "activated"

        due_date_url = f"/actions/{action['id']}/due-date"
        clear_date = {"due_date": None, "expected_revision": 2}
        updated = client.put(due_date_url, json=clear_date)
        assert updated.status_code == 200, updated.text
        assert updated.json()["settings"]["due_date"] is None
        assert updated.json()["revision"] == 3
        assert client.put(due_date_url, json=clear_date).json() == updated.json()
        assert (
            client.put(due_date_url, json={**clear_date, "due_date": "2026-12-13"}).status_code
            == 409
        )
        assert client.get(full_confirmation).json() == confirmed.json()

        revised = client.post(insights, json={"session_date": "2026-12-10"}).json()
        assert revised["draft_id"] != draft["draft_id"]
        assert client.get(f"{review_url}/C2/resolution").json()["status"] == "rejected"
        assert client.get(f"{review_url}/C3/resolution").json()["action"] == updated.json()
        assert client.put(f"{review_url}/C3/review", json=approve).status_code == 409


@pytest.mark.parametrize(
    ("invalid", "problem"),
    [
        ({"timing": "by Sunday"}, "timing"),
        ({"source_excerpt": "I will arrange a meeting."}, "source_excerpt"),
        ({"source_excerpt": "Is there anything else to do?", "source_ids": ["S3"]}, "client"),
        ({"source_ids": ["S999"]}, "source_ids"),
    ],
    ids=["timing", "paraphrased-quote", "therapist-quote", "unknown-source"],
)
@pytest.mark.parametrize("corrected", [True, False], ids=["corrected", "never-corrected"])
def test_unsupported_todo_is_retried_with_feedback_then_left_out_alone(
    recordings_dir: Path, invalid: dict, problem: str, corrected: bool
):
    fake = todo_client()
    parse = fake.responses.parse

    def parse_with_unsupported_todo(**kwargs):
        response = parse(**kwargs)
        if kwargs["text_format"] is SessionInsightsResult and not (
            corrected and fake.responses.insights_call_count > 1
        ):
            result = response.output_parsed
            result.action_candidates = [
                item.model_copy(update=invalid)
                if isinstance(item, TodoCandidate) and item.title == "Schedule manager meeting"
                else item
                for item in result.action_candidates
            ]
        return response

    fake.responses.parse = parse_with_unsupported_todo
    with configured_client(recordings_dir, fake) as client:
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        assert client.post(f"{base}/transcription").status_code == 200
        response = client.post(f"{base}/insights?include_todos=true", json={})
    assert response.status_code == 200, response.text
    result = response.json()["result"]

    prompts = [
        call["input"][0]["content"]
        for call in fake.responses.calls
        if call["text_format"] is SessionInsightsResult
    ]
    assert len(prompts) == 2
    assert problem in prompts[1].removeprefix(prompts[0])

    titles = [item.get("title") for item in result["action_candidates"] if item["type"] == "todo"]
    assert ("Schedule manager meeting" in titles) is corrected
    assert "Send the form" in titles
    kept_ids = {item["id"] for item in result["action_candidates"]}
    assert set(result["sections"][0]["bullets"][0]["candidate_ids"]) <= kept_ids
    flags = [flag["code"] for flag in result["review_flags"]]
    assert flags == ([] if corrected else ["missing_action_detail"])


@pytest.mark.parametrize(
    ("rejects_follow_up", "reflection"),
    [(True, False), (False, False), (True, True)],
    ids=["omit-theme", "guard-against-theme", "omit-reflection"],
)
def test_wording_pass_keeps_the_task_without_a_theme_or_debrief(
    recordings_dir: Path, rejects_follow_up: bool, reflection: bool
):
    fake = todo_client()
    parse = fake.responses.parse
    transcribe = fake.transcriptions.create
    follow_up = (
        "I'll jot down how I felt after the meeting."
        if reflection
        else "I want to know whether I can start before I feel ready."
    )
    wording_inputs = []

    def transcribe_with_theme(**kwargs):
        result = transcribe(**kwargs)
        result.segments[-1].text += f" {follow_up}"
        return result

    def parse_with_wording(**kwargs):
        if kwargs["text_format"] is TodoWordingResult:
            payload = json.loads(kwargs["input"][1]["content"])
            wording_inputs.append(payload)
            assert kwargs["store"] is False
            return SimpleNamespace(
                output_parsed=TodoWordingResult.model_validate(
                    {
                        "tasks": [
                            {
                                "candidate_id": "C2",
                                "decision": "keep",
                                "title": "Ask for a time to talk",
                                "brief": "Ask your manager to set up a time to talk.",
                                "behavior_source_id": "S4",
                                "behavior_excerpt": MEETING,
                            },
                            {
                                "candidate_id": "C3",
                                "decision": "omit" if rejects_follow_up else "keep",
                                "title": None
                                if rejects_follow_up
                                else "Try starting before you feel ready",
                                "brief": None
                                if rejects_follow_up
                                else "See whether you can start without feeling ready.",
                                "behavior_source_id": None if rejects_follow_up else "S4",
                                "behavior_excerpt": None if rejects_follow_up else follow_up,
                            },
                        ]
                    }
                )
            )
        response = parse(**kwargs)
        if kwargs["text_format"] is SessionInsightsResult:
            candidates = response.output_parsed.action_candidates
            candidates[2] = candidates[2].model_copy(
                update={
                    "title": "Note how the meeting felt"
                    if reflection
                    else "Try starting before ready",
                    "exact_task": follow_up,
                    "source_excerpt": follow_up,
                }
            )
        return response

    fake.transcriptions.create = transcribe_with_theme
    fake.responses.parse = parse_with_wording
    with configured_client(recordings_dir, fake) as client:
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        assert client.post(f"{base}/transcription").status_code == 200
        insights = f"{base}/insights?include_todos=true"
        response = client.post(insights, json={})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert [item["type"] for item in result["action_candidates"]] == ["record_mood", "todo"]
        todo = result["action_candidates"][1]
        assert todo["title"] == "Ask for a time to talk"
        assert todo["exact_task"] == "Ask your manager to set up a time to talk."
        assert todo["extracted_task"] == "Schedule a meeting with my manager"
        assert todo["timing"] == "by Friday"
        assert todo["source_ids"] == ["S4"]
        assert result["sections"][0]["bullets"][0]["candidate_ids"] == ["C1", "C2"]
        assert client.post(insights, json={}).json() == response.json()

    assert len(wording_inputs) == 1
    [wording_input] = wording_inputs
    assert [item["candidate_id"] for item in wording_input["tasks"]] == ["C2", "C3"]
    assert [item["id"] for item in wording_input["tasks"][0]["evidence"]] == ["S4"]
    assert wording_input["specialized_actions"][0]["type"] == "record_mood"


def test_saved_todo_draft_without_a_title_stays_readable(recordings_dir: Path):
    fake = todo_client()
    with configured_client(recordings_dir, fake) as client:
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        assert client.post(f"{base}/transcription").status_code == 200
        insights = f"{base}/insights?include_todos=true"
        assert client.post(insights, json={}).status_code == 200

        path = recordings_dir / f"{recording['id']}.insights.json"
        stored = json.loads(path.read_text())
        stored["prompt_version"] = "v0.9.0"
        for item in stored["result"]["action_candidates"]:
            if item["type"] == "todo":
                item.pop("title")
        result = json.loads(json.dumps(stored["result"]))
        for section in result["sections"]:
            for bullet in section["bullets"]:
                bullet.pop("item_id")
        input_data = json.loads(fake.responses.calls[-1]["input"][1]["content"].split("\n", 1)[1])
        del input_data["calendar"]
        service = client.app.state.session_insights_service
        stored["request_fingerprint"] = service._request_fingerprint(
            input_data, prompt_version="v0.9.0"
        )
        canonical = json.dumps(
            {"request_fingerprint": stored["request_fingerprint"], "result": result},
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
        )
        stored["draft_id"] = f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"
        path.write_text(json.dumps(stored))

        loaded = client.post(insights, json={})
        assert loaded.status_code == 200, loaded.text
        assert loaded.json()["draft_id"] == stored["draft_id"]
        assert "title" not in loaded.json()["result"]["action_candidates"][1]
        assert fake.responses.insights_call_count == 1


def test_failed_todo_review_can_retry_with_a_new_date(
    recordings_dir: Path, monkeypatch: pytest.MonkeyPatch
):
    with configured_client(recordings_dir, todo_client()) as client:
        recording = upload_recording(client)
        base = f"/recordings/{recording['id']}"
        assert client.post(f"{base}/transcription").status_code == 200
        draft = client.post(f"{base}/insights?include_todos=true", json={}).json()
        service = client.app.state.action_service
        atomic_write = service._atomic_write

        def fail_review_write(path, payload):
            if path.parent == service.reviews_directory:
                raise ActionStorageError("Simulated review write failure")
            atomic_write(path, payload)

        approval = {
            **review_context(draft),
            "disposition": "activate",
            "settings": {
                "exact_task": draft["result"]["action_candidates"][1]["exact_task"],
                "due_date": None,
            },
        }
        endpoint = f"{base}/action-candidates/C2/review"
        with monkeypatch.context() as patch:
            patch.setattr(service, "_atomic_write", fail_review_write)
            assert client.put(endpoint, json=approval).status_code == 502
        assert client.get("/actions?include_todos=true").json() == {"actions": []}

        approval["settings"]["due_date"] = "2026-12-11"
        reviewed = client.put(endpoint, json=approval)
        assert reviewed.status_code == 200, reviewed.text
        assert reviewed.json()["action"]["settings"]["due_date"] == "2026-12-11"
        assert len(client.get("/actions?include_todos=true").json()["actions"]) == 1


@pytest.mark.parametrize(
    ("written", "shown"),
    [
        (
            "Note what was said; if you could not do it, say so in as many " + "words " * 30,
            "Note what was said.",
        ),
        (
            "Note what was said, how it felt, and what " + "happened " * 30,
            "Note what was said, how it felt.",
        ),
        ("Wordswithoutabreak" * 20, None),
        ("x" * (TODO_POINT_LENGTH - 1) + ".", "x" * (TODO_POINT_LENGTH - 1) + "."),
    ],
    ids=["last-clause", "last-comma", "nothing-complete", "complete-at-the-limit"],
)
def test_point_stopped_at_the_length_limit_never_ends_mid_sentence(written, shown):
    # The provider enforces the schema limit by stopping there, even in the middle of a sentence.
    wording = TodoWording(
        candidate_id="C1",
        decision="keep",
        title="Call the shop",
        brief="Make one call.",
        points=[{"label": "After", "text": written[:TODO_POINT_LENGTH]}],
        behavior_source_id="S1",
        behavior_excerpt="I'll call",
    )
    expected = "Make one call." if shown is None else f"Make one call.\n\n• After: {shown}"
    assert SessionInsightsService._todo_text(wording) == expected
