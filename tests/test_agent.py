import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.agent import AgentDecision, ReviewTarget
from app.schemas.session_insights import RecordMoodConfiguration, SessionInsightsResult
from tests.test_actions import reviewed_settings
from tests.test_workspaces import ORIGIN, WorkspaceTestClient, open_workspace

RUNS = "/api/demo/agent/runs"


class PlannerFixture(WorkspaceTestClient):
    def __init__(self):
        super().__init__()
        parse = self.responses.parse
        self.facts = []
        self.choices = []
        self.prior_label_scale = False

        def respond(**kwargs):
            if kwargs["text_format"] is not AgentDecision:
                response = parse(**kwargs)
                if self.prior_label_scale and kwargs["text_format"] is SessionInsightsResult:
                    response.output_parsed.action_candidates[
                        0
                    ].configuration = RecordMoodConfiguration(input_kind="label")
                return response
            facts = json.loads(kwargs["input"][1]["content"])
            assert kwargs["store"] is False
            assert 0 < kwargs["timeout"] <= 20
            self.facts.append(facts)
            choice = self.choices.pop(0)
            if isinstance(choice, Exception):
                raise choice
            return SimpleNamespace(output_parsed=AgentDecision(choice=choice))

        self.responses.parse = respond


@pytest.fixture
def guest(tmp_path):
    provider = PlannerFixture()
    settings = Settings(
        _env_file=None,
        workspace_origin=ORIGIN,
        recordings_dir=tmp_path,
        agent_inspector_enabled=True,
    )
    with TestClient(
        create_app(settings, provider), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as client:
        workspace = open_workspace(client)
        yield client, provider, client.app.state.workspace_registry.services[workspace].agent_runner


def sample(client):
    demo = client.post("/api/demo/transcripts", json={"case": "mood-check-in"}).json()
    rid = demo["recording_id"]
    result = client.post(
        f"/api/recordings/{rid}/insights", json={"session_date": demo["session_date"]}
    )
    assert result.status_code == 200, result.text
    data = result.json()
    target = {k: data[k] for k in ("recording_id", "draft_id", "source_version")}
    return target, data["result"]


def review(client, target, result, *, skip=False):
    base = "/api/recordings/" + target["recording_id"]
    keys = {k: target[k] for k in ("draft_id", "source_version")}
    candidate = result["action_candidates"][0]
    payload = (
        {"disposition": "reject"}
        if skip
        else {
            "disposition": "activate",
            "settings": reviewed_settings(candidate)
            | {
                "duration_kind": "ongoing",
                "duration_days": None,
                "preferred_check_in_time": "20:00",
                "preferred_time_zone": "Europe/Belgrade",
                "schedule_origin": "user_selected",
            },
        }
    )
    saved = client.put(
        base + "/action-candidates/" + candidate["id"] + "/review", json=keys | payload
    )
    assert saved.status_code == 200, saved.text
    assert client.put(base + "/actions/confirmation", json=keys).status_code == 200
    items = [
        {"item_id": b["item_id"], "disposition": "retained", "displayed_text": b["text"]}
        for section in result["sections"]
        for b in section["bullets"]
    ]
    response = client.put(base + "/insights/review", json=keys | {"items": items})
    assert response.status_code == 200, response.text
    return saved.json()


def start(client, target):
    res = client.post(RUNS, json=target)
    assert res.status_code == 202, res.text
    return RUNS + "/" + res.json()["run_id"]


@pytest.mark.parametrize("skip", [False, True])
def test_wait_verify_and_isolate(guest, skip):
    client, fake, runner = guest
    target, result = sample(client)
    fake.choices = ["resolve_actions", "review_setup"]
    path = start(client, target)
    snap = client.get(path).json()
    assert snap["status"] == "waiting_for_user", snap
    assert snap["events"][2]["outcome"] == "needs_setup"
    assert client.get("/api/actions").json()["actions"] == []
    assert start(client, target) == path
    assert len(fake.facts) == 2
    assert client.post(path + "/recheck").json() == snap
    assert target["recording_id"] not in json.dumps(fake.facts)
    assert "source_excerpt" not in json.dumps(snap)
    with closing(TestClient(client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as second:
        open_workspace(second)
        assert second.get(path).status_code == 404
        assert second.post(RUNS, json=target).status_code == 404
    review(client, target, result, skip=skip)
    final = client.post(path + "/recheck").json()
    assert final["status"] == "completed", final
    assert final["events"][-1]["outcome"] == ("rejected" if skip else "activated")
    assert client.post(path + "/recheck").json() == final
    assert client.delete("/api/demo/data").status_code == 204
    assert client.get(path).status_code == 409


@pytest.mark.parametrize("early_read", [False, True])
def test_concurrent_skip_replans(guest, monkeypatch, early_read):
    client, fake, runner = guest
    review(client, *sample(client))
    target, result = sample(client)
    fake.choices = (
        ["resolve_actions", "read_review_state", "read_schedule", "finish"]
        if early_read
        else ["resolve_actions", "read_schedule", "read_review_state", "finish"]
    )
    lookup = Event()
    release = Event()
    schedule = runner.tools.schedule

    def pause(match):
        lookup.set()
        assert release.wait(5)
        return schedule(match)

    monkeypatch.setattr(runner.tools, "schedule", pause)
    with ThreadPoolExecutor() as pool:
        job = pool.submit(start, client, target)
        try:
            assert lookup.wait(3), fake.facts
            path = start(client, target)
            current = client.get(path).json()
            assert current["events"][-1]["state"] == "running"
            review(client, target, result, skip=True)
        finally:
            release.set()
        assert job.result() == path
    snap = client.get(path).json()
    assert snap["status"] == "completed", snap
    events = snap["events"]
    change = next(e for e in events if e["outcome"] == "review_changed")
    replan = events[events.index(change) + 1]
    assert replan["kind"] == "replan"
    assert replan["previous"] == "read_schedule"
    assert replan["based_on"] == change["id"]
    assert replan["choice"] == ("finish" if early_read else "read_review_state")
    assert len(fake.facts) == 4
    assert sum(e["kind"] == "tool_call" for e in events) == 3
    assert events[-1]["outcome"] == "rejected"
    assert len(client.get("/api/actions").json()["actions"]) == 1


def test_no_uploads_or_arbitrary_choices(guest):
    client, fake, _ = guest
    target, _ = sample(client)
    assert client.post(RUNS, json=target | {"draft_id": "old"}).status_code == 409
    rid = client.post(
        "/api/recordings", files={"file": ("sample.wav", b"audio", "audio/wav")}
    ).json()["id"]
    assert client.post(RUNS, json=target | {"recording_id": rid}).status_code == 404
    assert client.post(RUNS, json=target | {"tool": "delete"}).status_code == 422
    assert client.get(RUNS + "/" + str(uuid4())).status_code == 404
    fake.choices = ["finish"]
    snap = client.get(start(client, target)).json()
    assert snap["status"] == "stopped"
    assert snap["events"][-1]["outcome"] == "unavailable"


def previous_session(client, fake, *, conflict):
    fake.prior_label_scale = conflict
    try:
        return review(client, *sample(client))["action"]
    finally:
        fake.prior_label_scale = False


@pytest.mark.parametrize("conflict", [False, True])
def test_returning_guest(guest, conflict):
    client, fake, _ = guest
    action = previous_session(client, fake, conflict=conflict)
    target, result = sample(client)
    fake.choices = ["resolve_actions"] + (
        ["review_conflict"] if conflict else ["read_schedule", "review_reuse"]
    )
    path = start(client, target)
    snapshot = client.get(path).json()
    assert snapshot["status"] == "waiting_for_user", snapshot
    assert snapshot["events"][2]["outcome"] == ("conflict" if conflict else "already_active")
    assert snapshot["events"][-2]["choice"] == ("review_conflict" if conflict else "review_reuse")
    if conflict:
        assert "review_reuse" not in fake.facts[-1]["allowed"]
    else:
        assert snapshot["events"][5]["outcome"] == "scheduled"
    saved = review(client, target, result, skip=conflict)
    if not conflict:
        assert saved["action"]["id"] == action["id"]
        assert saved["action"]["settings"] == action["settings"]
    final = client.post(path + "/recheck").json()
    assert final["status"] == "completed"
    assert final["events"][-1]["outcome"] == ("rejected" if conflict else "linked_existing")
    assert len(client.get("/api/actions").json()["actions"]) == 1


def test_provider_failure_keeps_review_usable(guest):
    client, fake, _ = guest
    target, result = sample(client)
    fake.choices = ["resolve_actions", TimeoutError("private provider message")]
    response = client.get(start(client, target))
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["events"][-1]["outcome"] == "limit"
    assert "private provider message" not in response.text
    assert review(client, target, result, skip=True)["disposition"] == "rejected"


def test_restart_only_retries_interrupted_runs(guest):
    client, fake, runner = guest
    target, _ = sample(client)
    snap, started = runner.start(ReviewTarget.model_validate(target))
    assert started
    runner.owner = uuid4()
    path = RUNS + "/" + str(snap.run_id)
    interrupted = client.get(path).json()
    assert interrupted["events"][-1]["outcome"] == "interrupted"
    fake.choices = ["resolve_actions", "review_setup"]
    assert start(client, target) == path
    resumed = client.get(path).json()
    assert resumed["status"] == "waiting_for_user"
    assert resumed["revision"] > interrupted["revision"]


def test_flag_off_does_not_register_agent(tmp_path):
    settings = Settings(
        _env_file=None,
        workspace_origin=ORIGIN,
        recordings_dir=tmp_path,
        agent_inspector_enabled=False,
    )
    with TestClient(
        create_app(settings, PlannerFixture()), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as client:
        open_workspace(client)
        assert client.post("/api/demo/session").json()["agent_inspector"] is False
        assert client.post(RUNS, json={}).status_code == 404
