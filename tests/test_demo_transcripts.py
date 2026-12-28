import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.session_insights import SessionInsightsResult, TodoWordingResult
from app.services.demo_transcripts import DEMO_SESSION_DATE, demo_transcript_text
from tests.elevenlabs_fixture import create_app_with_mocked_transcription
from tests.test_session_insights import FakeOpenAIClient


@pytest.mark.parametrize(
    ("case", "speaker", "turn_count", "marker"),
    [
        ("low-mood", "Maya", 86, "so I can focus on the right thing"),
        ("social-anxiety", "Ravi", 140, "I was avoiding a task about avoidance"),
        ("perfectionism", "Leila", 136, "I'll do that experiment once if the right email arrives"),
        ("mood-check-in", "Maya", 6, "whole day felt"),
    ],
)
def test_demo_transcript_uses_the_normal_summary_pipeline_without_audio(
    tmp_path: Path, case: str, speaker: str, turn_count: int, marker: str
) -> None:
    fake = FakeOpenAIClient()
    if case == "social-anxiety":
        parse = fake.responses.parse

        def parse_with_declined_mood(**kwargs):
            response = parse(**kwargs)
            if kwargs["text_format"] is SessionInsightsResult:
                response.output_parsed.mood_tracking_declined = True
            return response

        fake.responses.parse = parse_with_declined_mood
    settings = Settings(
        recordings_dir=tmp_path, demo_transcripts_enabled=True, openai_api_key="test"
    )
    with TestClient(create_app_with_mocked_transcription(settings, fake)) as client:
        prepared = client.post("/demo/transcripts", json={"case": case})
        assert prepared.status_code == 201
        data = prepared.json()
        assert marker in data["text"]
        source = demo_transcript_text(case, DEMO_SESSION_DATE)
        if case == "mood-check-in":
            dialogue = source
        else:
            header, dialogue = source.split("\n\n", 1)
            assert header.startswith("FICTIONAL CBT-STYLE DEMO TRANSCRIPT — NOT PATIENT DATA")
            assert f": {speaker} —" in header
        lines = [line for line in dialogue.splitlines() if line.strip()]
        assert len(lines) == len(data["turns"]) == turn_count
        assert data["text"].splitlines() == lines
        roles = {"Therapist": "therapist", speaker: "client"}
        for line, turn in zip(lines, data["turns"], strict=True):
            label, text = line.split(": ", 1)
            assert turn == {"role": roles[label], "text": text}
        assert data["model"] == "fictional-transcript"
        assert {path.suffix for path in tmp_path.iterdir()} == {".json", ".demo-session"}
        assert data["session_date"] == "2027-05-10"
        assert client.post(f"/recordings/{data['recording_id']}/transcription").status_code == 404
        assert not fake.elevenlabs.calls

        summary = client.post(
            f"/recordings/{data['recording_id']}/insights?include_todos=true",
            json={"session_date": data["session_date"]},
        )
        assert summary.status_code == 200, summary.text
        candidates = summary.json()["result"]["action_candidates"]
        if case == "social-anxiety":
            assert candidates == []
            cached = client.post(
                f"/recordings/{data['recording_id']}/insights?include_todos=true",
                json={"session_date": data["session_date"]},
            )
            assert cached.json() == summary.json()
        else:
            [candidate] = candidates
            assert candidate["type"] == "record_mood"
            assert candidate["source_ids"] == []
            assert candidate["source_excerpt"] == ""
            resolution = client.get(
                f"/recordings/{data['recording_id']}/action-candidates/{candidate['id']}/resolution"
            )
            assert resolution.status_code == 200
            assert resolution.json()["status"] == "needs_setup"
        assert client.get("/actions").json() == {"actions": []}
        assert fake.responses.insights_call_count == 1
        model_input = json.loads(fake.responses.calls[-1]["input"][1]["content"].split("\n", 1)[1])
        assert model_input["segments"] == [
            {"id": f"S{index}", "origin": "transcript", **turn}
            for index, turn in enumerate(data["turns"], start=1)
        ]
        assert not fake.elevenlabs.calls

        assert client.delete("/demo/data").status_code == 204
        assert not list(tmp_path.glob(f"{data['recording_id']}*"))


@pytest.mark.parametrize("env", ["development", "production"])
def test_disabled_demo_route_is_unavailable(tmp_path: Path, env: str) -> None:
    settings = Settings(recordings_dir=tmp_path, app_env=env, demo_transcripts_enabled=False)
    with TestClient(create_app(settings)) as client:
        assert client.post("/demo/transcripts", json={"case": "low-mood"}).status_code == 404


def test_hosted_picker_can_load_samples_without_enabling_reset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DEMO_TRANSCRIPTS_ENABLED", raising=False)
    settings = Settings(_env_file=None, recordings_dir=tmp_path, app_env="production")
    with TestClient(create_app(settings)) as client:
        assert client.post("/demo/transcripts", json={"case": "low-mood"}).status_code == 201
        assert client.delete("/demo/data").status_code == 404


def test_demo_route_does_not_accept_custom_transcripts(tmp_path: Path) -> None:
    settings = Settings(recordings_dir=tmp_path, demo_transcripts_enabled=True)
    with TestClient(create_app(settings)) as client:
        assert client.post("/demo/transcripts", json={"case": "other"}).status_code == 422
        assert (
            client.post(
                "/demo/transcripts", json={"case": "low-mood", "text": "not a fixture"}
            ).status_code
            == 422
        )
        assert not list(tmp_path.iterdir())


def test_leila_review_keeps_the_email_conditions_and_fixed_mood_plan(tmp_path: Path) -> None:
    fake = FakeOpenAIClient(record_mood_candidate=True)
    parse = fake.responses.parse
    email_plan = (
        "If a suitable routine parcel email arrives before we meet next, "
        "read your own reply once and send it yourself. "
        "Exclude high-stakes messages and skip reassurance from your sister or a writing tool. "
        "Record the read count, your actual anxiety before and after, and any observed reply. "
        "Record no opportunity if no suitable email arrives."
    )
    medical_note = (
        "You wondered about the headaches and said you would ask your prescriber privately."
    )

    def parse_with_leila(**kwargs):
        if kwargs["text_format"] is TodoWordingResult:
            wording_input = json.loads(kwargs["input"][1]["content"])
            [task] = wording_input["tasks"]
            assert task["candidate_id"] == "C2"
            assert task["preserve_task_details"] is True
            # The app will not show this window separately, so the wording has to carry it.
            assert task["timing"] is None
            return SimpleNamespace(
                output_parsed=TodoWordingResult.model_validate(
                    {
                        "tasks": [
                            {
                                "candidate_id": "C2",
                                "decision": "keep",
                                "title": "Try a one-read parcel reply",
                                "brief": "Reply to one routine parcel email\nbefore we meet next. ",
                                "points": [
                                    {
                                        "label": "Keep in mind",
                                        "text": "Read your reply once, then send it yourself.",
                                    },
                                    {
                                        "label": "If it doesn't come up",
                                        "text": " Write “No opportunity.” ",
                                    },
                                ],
                                "behavior_source_id": "S84",
                                "behavior_excerpt": "One read of my own reply",
                            }
                        ]
                    }
                )
            )
        response = parse(**kwargs)
        result = response.output_parsed.model_dump()
        mood = result["action_candidates"][0]
        mood.update(
            exact_task="Record whole-day mood for seven evenings.",
            frequency="every evening",
            timing="eight thirty in the evening, after dinner, Dubai time",
            source_excerpt="Yes. I'd like that.",
            source_ids=["S102", "S104", "S108", "S111", "S112"],
            start_date="2027-05-10",
            end_date="2027-05-16",
            suggested_schedule={"time": "20:30", "time_zone": "Asia/Dubai", "duration_days": 7},
        )
        result["action_candidates"].extend(
            {
                "id": candidate_id,
                "type": "todo",
                "state": "review_ready",
                "actor": "client",
                "title": title,
                "exact_task": task,
                "timing": "before we meet next" if candidate_id == "C2" else None,
                "source_excerpt": excerpt,
                "source_ids": sources,
            }
            for candidate_id, title, task, excerpt, sources in (
                (
                    "C2",
                    "Try a parcel reply",
                    email_plan,
                    "I'll do that experiment once if the right email arrives",
                    ["S62", "S64", "S70", "S82", "S84"],
                ),
                (
                    "C3",
                    "Ask about the headaches",
                    "Ask your prescriber about the headaches.",
                    "I'll ask my prescriber about the headaches.",
                    ["S114", "S116"],
                ),
            )
        )
        result["facts"][0].update(text=medical_note, source_ids=["S114", "S116"])
        result["sections"][0].update(key="additional_topics", heading="Other points worth keeping")
        result["sections"][0]["bullets"][0].update(text=medical_note, candidate_ids=["C3"])
        result["review_flags"] = [
            {
                "code": "safety_sensitive_content",
                "detail": "The private medication question stays in the narrative.",
                "source_ids": ["S114", "S116", "S118"],
                "candidate_ids": [],
            }
        ]
        response.output_parsed = SessionInsightsResult.model_validate(result)
        return response

    fake.responses.parse = parse_with_leila
    settings = Settings(
        recordings_dir=tmp_path, demo_transcripts_enabled=True, openai_api_key="test"
    )
    with TestClient(create_app_with_mocked_transcription(settings, fake)) as client:
        sample_response = client.post("/demo/transcripts", json={"case": "perfectionism"})
        assert sample_response.status_code == 201
        sample = sample_response.json()
        base = f"/recordings/{sample['recording_id']}"
        insights = f"{base}/insights?include_todos=true"
        response = client.post(insights, json={"session_date": sample["session_date"]})
        assert response.status_code == 200, response.text
        draft = response.json()
        assert client.post(insights, json={"session_date": sample["session_date"]}).json() == draft
        result = draft["result"]
        mood, email = result["action_candidates"]
        assert email["title"] == "Try a one-read parcel reply"
        # The card is short and scannable. The full agreement stays saved behind it.
        assert email["exact_task"] == (
            "Reply to one routine parcel email before we meet next.\n\n"
            "• Keep in mind: Read your reply once, then send it yourself.\n"
            "• If it doesn't come up: Write “No opportunity.”"
        )
        assert email["extracted_task"] == email_plan
        assert email["timing"] is None
        [note] = result["sections"][0]["bullets"]
        assert note["text"] == medical_note
        assert note["candidate_ids"] == []
        assert result["review_flags"] == []
        assert client.get(f"{base}/action-candidates/C3/resolution").status_code == 404
        schedule = mood["suggested_schedule"]
        assert schedule == {"time": "20:30", "time_zone": "Asia/Dubai", "duration_days": 7}
        reviewed = {
            key: mood[key]
            for key in (
                "what_to_record",
                "exact_task",
                "frequency",
                "timing",
                "reference_period",
                "start_date",
                "end_date",
                "configuration",
            )
        } | {
            "cadence": "daily",
            "duration_kind": "fixed",
            "duration_days": schedule["duration_days"],
            "preferred_check_in_time": schedule["time"],
            "preferred_time_zone": schedule["time_zone"],
        }
        saved = client.put(
            f"{base}/action-candidates/C1/review",
            json={
                "draft_id": draft["draft_id"],
                "source_version": draft["source_version"],
                "disposition": "activate",
                "settings": reviewed,
            },
        )
        assert saved.status_code == 200, saved.text
        action = saved.json()["action"]
        assert action["reminders_enabled"] is False
        assert {key: action["settings"][key] for key in reviewed} == reviewed
