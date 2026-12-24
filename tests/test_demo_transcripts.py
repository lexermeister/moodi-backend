from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from tests.test_session_insights import FakeOpenAIClient


@pytest.mark.parametrize(
    ("case", "marker"),
    [
        ("low-mood", "twelve minutes"),
        ("social-anxiety", "on the train"),
        ("perfectionism", "six times"),
        ("mood-check-in", "whole day felt"),
    ],
)
def test_demo_transcript_uses_the_normal_summary_pipeline_without_audio(
    tmp_path: Path, case: str, marker: str
) -> None:
    fake = FakeOpenAIClient()
    settings = Settings(
        recordings_dir=tmp_path, demo_transcripts_enabled=True, openai_api_key="test"
    )
    with TestClient(create_app(settings, fake)) as client:
        prepared = client.post("/demo/transcripts", json={"case": case})
        assert prepared.status_code == 201
        data = prepared.json()
        assert marker in data["text"]
        assert {turn["role"] for turn in data["turns"]} == {"therapist", "client"}
        assert data["session_date"] == "2027-05-10"
        assert client.post(f"/recordings/{data['recording_id']}/transcription").status_code == 404
        assert not fake.audio.transcriptions.calls

        summary = client.post(
            f"/recordings/{data['recording_id']}/insights?include_todos=true",
            json={"session_date": data["session_date"]},
        )
        assert summary.status_code == 200, summary.text
        [candidate] = summary.json()["result"]["action_candidates"]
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
        assert marker in fake.responses.calls[-1]["input"][1]["content"]
        assert not fake.audio.transcriptions.calls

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
