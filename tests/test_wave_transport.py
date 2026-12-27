"""Native conversation routes share the existing Wave agent without exposing its inspector."""

from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from tests.test_agent import PlannerFixture
from tests.test_private import auth_response, bearer, private_settings
from tests.test_wave_agent import answer, mock_wave
from tests.test_workspaces import ORIGIN, open_workspace


def payload(message="Prepare my next session", sequence=1, **extra):
    return {"message": message, "sequence": sequence, "time_zone": "Europe/Belgrade"} | extra


def provider():
    fake = PlannerFixture()

    def decide(facts):
        if facts["message"] == "Prepare my next session":
            return answer("open_wave_brief", intent="request")
        return answer("reply_wave", question="Thanks for sharing.")

    mock_wave(fake, decide)
    return fake


def test_local_native_wave_conversation_has_no_inspector(tmp_path):
    settings = Settings(
        _env_file=None, recordings_dir=tmp_path, wave_agent_enabled=True, app_env="development"
    )
    with TestClient(create_app(settings, provider())) as client:
        assert client.get("/wave/availability").json() == {"available": True}
        run_id = uuid4()
        path = f"/wave/{run_id}"
        first = client.post(path, json=payload())
        assert first.status_code == 200
        assert first.json()["destination"] == "brief"
        second = client.post(path, json=payload("Just checking in", sequence=2))
        assert second.status_code == 200
        assert second.json()["message"] == "Thanks for sharing."
        assert client.post(path, json=payload(sequence=2)).status_code == 409
        assert client.get(path).status_code == 405
        assert client.get(f"/demo/agent/wave/{run_id}").status_code == 404


def test_unscoped_production_wave_stays_disabled(tmp_path):
    settings = Settings(
        _env_file=None, recordings_dir=tmp_path, wave_agent_enabled=True, app_env="production"
    )
    with TestClient(create_app(settings, provider())) as client:
        assert client.get("/wave/availability").json() == {"available": False}
        assert client.post(f"/wave/{uuid4()}", json=payload()).status_code == 404


def test_guest_can_chat_without_enabling_execution_inspector(tmp_path):
    settings = Settings(
        _env_file=None, recordings_dir=tmp_path, workspace_origin=ORIGIN, wave_agent_enabled=True
    )
    with TestClient(
        create_app(settings, provider()), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as client:
        assert client.get("/api/wave/availability").status_code == 401
        open_workspace(client)
        assert client.get("/api/wave/availability").json() == {"available": True}
        run_id = uuid4()
        assert client.post(f"/api/wave/{run_id}", json=payload()).json()["destination"] == "brief"
        assert client.get(f"/api/demo/agent/wave/{run_id}").status_code == 404


def test_invited_native_wave_is_scoped_to_account(tmp_path):
    app = create_app(
        private_settings(tmp_path, wave_agent_enabled=True),
        provider(),
        auth_transport=httpx.MockTransport(auth_response),
    )
    with TestClient(app) as client:
        path = f"/private-api/wave/{uuid4()}"
        assert client.post(path, json=payload()).status_code == 401
        assert client.get("/private-api/wave/availability", headers=bearer()).json() == {
            "available": True
        }
        # The same run ID is a separate conversation in each owner's storage.
        assert client.post(path, headers=bearer("A"), json=payload()).status_code == 200
        assert client.post(path, headers=bearer("B"), json=payload()).status_code == 200
        assert client.post(path, headers=bearer("A"), json=payload()).status_code == 409
        assert client.get(path, headers=bearer("B")).status_code == 405
