"""Wave can run on its own model. Everything else keeps the shared one."""

from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from scripts.evaluate_wave import summarize_session
from tests.test_workspaces import ORIGIN, open_workspace
from tests.wave_chat_fixture import wave_provider


@pytest.mark.parametrize(
    "chosen, wave",
    [
        ({}, ("gpt-6-luna", "none")),
        ({"openai_insights_model": "shared"}, ("shared", "none")),
        (
            {"openai_wave_model": "wave-only", "openai_wave_reasoning_effort": "low"},
            ("wave-only", "low"),
        ),
    ],
)
def test_wave_can_have_its_own_model_and_the_summary_keeps_the_shared_one(tmp_path, chosen, wave):
    provider, used = wave_provider(), {}
    parse = provider.responses.parse

    def respond(**kwargs):
        used[kwargs["text_format"].__name__] = (kwargs["model"], kwargs["reasoning"]["effort"])
        return parse(**kwargs)

    provider.responses.parse = respond
    settings = Settings(
        _env_file=None,
        workspace_origin=ORIGIN,
        wave_agent_enabled=True,
        recordings_dir=tmp_path,
        **chosen,
    )
    with TestClient(create_app(settings, provider), base_url=ORIGIN) as client:
        client.headers["Origin"] = ORIGIN
        open_workspace(client)
        summarize_session(client)
        body = {"sequence": 1, "message": "Hello", "time_zone": "UTC"}
        assert client.post(f"/api/wave/{uuid4()}", json=body).status_code == 200
    shared = chosen.get("openai_insights_model", "gpt-6-luna")
    assert used.pop("WaveDecision") == wave
    assert used and set(used.values()) == {(shared, "none")}
