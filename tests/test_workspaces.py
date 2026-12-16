import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from app.api.workspace_sessions import COOKIE
from app.core.config import Settings
from app.main import create_app
from app.schemas.session_insights import SessionInsightsResult
from tests.test_actions import entry_values, reviewed_settings
from tests.test_pre_session_insights import BriefClient
from tests.test_transcriptions import FakeOpenAIClient

ORIGIN = "https://demo.example"


def test_recording_and_transcription_stay_in_the_current_workspace(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None, workspace_origin=ORIGIN, recordings_dir=tmp_path, openai_api_key="test"
    )
    fake = FakeOpenAIClient()
    first = TestClient(create_app(settings, fake), base_url=ORIGIN, headers={"Origin": ORIGIN})
    with (
        first,
        closing(TestClient(first.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as second,
    ):
        upload = {"file": ("session.wav", b"test audio", "audio/wav")}
        assert first.post("/api/recordings", files=upload).status_code == 401
        workspace_id = open_workspace(first)
        open_workspace(second)
        saved = first.post("/api/recordings", files=upload)
        assert saved.status_code == 201, saved.text
        recording_id = saved.json()["id"]
        path = f"/api/recordings/{recording_id}/transcription"
        assert second.post(path).status_code == 404
        assert not fake.transcriptions.calls
        completed = first.post(path)
        assert completed.status_code == 200, completed.text
        assert {turn["role"] for turn in completed.json()["turns"]} == {"client", "therapist"}
        assert fake.transcriptions.calls[0]["audio_bytes"] == b"test audio"
        assert (tmp_path / "workspaces" / workspace_id / f"{recording_id}.wav").is_file()


class WorkspaceTestClient(BriefClient):
    def __init__(self):
        super().__init__()
        parse = self.responses.parse

        def parse_workspace_output(**kwargs):
            response = parse(**kwargs)
            if kwargs["text_format"] is SessionInsightsResult:
                source = json.loads(kwargs["input"][1]["content"].split("\n", 1)[1])
                segment = next(
                    item for item in source["segments"] if "scale of zero" in item["text"]
                )
                candidate = response.output_parsed.action_candidates[0]
                response.output_parsed = response.output_parsed.model_copy(
                    update={
                        "action_candidates": [
                            candidate.model_copy(
                                update={
                                    "source_excerpt": segment["text"],
                                    "source_ids": [segment["id"]],
                                    "start_date": None,
                                    "end_date": None,
                                }
                            )
                        ]
                    }
                )
            return response

        self.responses.parse = parse_workspace_output


def open_workspace(browser: TestClient) -> str:
    response = browser.post("/api/demo/session")
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert {"secure", "httponly", "samesite=lax"} <= {
        flag.strip().lower() for flag in response.headers["set-cookie"].split(";")
    }
    workspace_id = response.json()["workspace_id"]
    browser.headers["X-Moodi-Workspace"] = workspace_id
    assert browser.get("/api/demo/session").status_code == 204
    return workspace_id


def save_progress(browser: TestClient, rating: int, note: str) -> tuple[str, str]:
    loaded = browser.post("/api/demo/transcripts", json={"case": "mood-check-in"})
    assert loaded.status_code == 201, loaded.text
    recording_id = loaded.json()["recording_id"]
    session_date = loaded.json()["session_date"]
    response = browser.post(
        f"/api/recordings/{recording_id}/insights", json={"session_date": session_date}
    )
    assert response.status_code == 200, response.text
    insights = response.json()
    candidate = insights["result"]["action_candidates"][0]
    response = browser.put(
        f"/api/recordings/{recording_id}/action-candidates/{candidate['id']}/review",
        json={
            "draft_id": insights["draft_id"],
            "source_version": insights["source_version"],
            "disposition": "activate",
            "settings": reviewed_settings(candidate)
            | {"duration_kind": "ongoing", "duration_days": None},
        },
    )
    assert response.status_code == 200, response.text
    action_id = response.json()["action"]["id"]
    now = datetime.now(UTC)
    response = browser.post(
        f"/api/actions/{action_id}/entries/{uuid4()}/confirm",
        json={
            "values": entry_values(
                mood_value=rating,
                context=note,
                relevant_date=now.date().isoformat(),
                entry_time=now.isoformat(),
            )
            | {"timezone_offset_minutes": 0},
            "idempotency_key": "save-mood",
        },
    )
    assert response.status_code == 200, response.text
    return recording_id, action_id


def test_visitors_resume_separate_progress_after_restart(tmp_path: Path):
    settings = Settings(
        _env_file=None, workspace_origin=ORIGIN, recordings_dir=tmp_path, openai_api_key="test"
    )
    fake = WorkspaceTestClient()
    first = TestClient(create_app(settings, fake), base_url=ORIGIN, headers={"Origin": ORIGIN})
    with (
        first,
        closing(TestClient(first.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as second,
    ):
        assert first.get("/api/actions").status_code == 401
        assert (
            first.post("/api/demo/session", headers={"Origin": "https://other.example"}).status_code
            == 403
        )
        assert first.post("/demo/transcripts", json={"case": "mood-check-in"}).status_code == 404
        first_workspace, second_workspace = open_workspace(first), open_workspace(second)
        assert first_workspace != second_workspace
        first_recording, first_action = save_progress(first, 3, "First guest check-in")
        second_recording, second_action = save_progress(second, 8, "Second guest check-in")
        assert first.get(f"/api/actions/{second_action}").status_code == 404
        assert (
            second.post(f"/api/recordings/{first_recording}/insights", json={}).status_code == 404
        )
        for browser, recording_id, note in (
            (first, first_recording, "First guest check-in"),
            (second, second_recording, "Second guest check-in"),
        ):
            response = browser.post(
                "/api/pre-session-insights", json={"recording_id": recording_id, "time_zone": "UTC"}
            )
            assert response.status_code == 200, response.text
            evidence = str(fake.calls[-1])
            assert note in evidence
            assert ("First guest check-in" in evidence) != ("Second guest check-in" in evidence)
        cookies = [browser.cookies.get(COOKIE) for browser in (first, second)]

    first = TestClient(create_app(settings, fake), base_url=ORIGIN, headers={"Origin": ORIGIN})
    with (
        first,
        closing(TestClient(first.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as second,
    ):
        for browser, token, workspace_id, action_id, rating in zip(
            (first, second),
            cookies,
            (first_workspace, second_workspace),
            (first_action, second_action),
            (3, 8),
            strict=True,
        ):
            browser.cookies.set(COOKIE, token)
            assert open_workspace(browser) == workspace_id
            assert [item["id"] for item in browser.get("/api/actions").json()["actions"]] == [
                action_id
            ]
            entries = browser.get(f"/api/actions/{action_id}/entries").json()["entries"]
            assert [entry["values"]["mood_value"] for entry in entries] == [rating]
        assert first.delete("/api/demo/data").status_code == 204
        assert first.get("/api/actions").status_code == 409  # Old tab using the replaced workspace.
        assert open_workspace(first) != first_workspace
        assert first.get("/api/actions").json()["actions"] == []
        assert second.get(f"/api/actions/{second_action}").status_code == 200
