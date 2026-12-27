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


def mock_check_in_models(fake):
    from app.schemas.mood_preparation import (
        GeneratedMoodOpening,
        GeneratedMoodReflection,
        GeneratedMoodSummary,
    )
    from tests.test_mood_reflection import ReflectionClient

    mood = ReflectionClient()
    original = fake.responses.parse

    def dispatch(**kwargs):
        if kwargs["text_format"] in (
            GeneratedMoodOpening,
            GeneratedMoodReflection,
            GeneratedMoodSummary,
        ):
            return mood.responses.parse(**kwargs)
        return original(**kwargs)

    fake.responses.parse = dispatch
    return mood


def open_check_in(client, fake):
    target, result = sample(client)
    action = review(client, target, result)["action"]
    base = f"/api/actions/{action['id']}/entries"
    entry = client.post(
        base + "/today", json={"time_zone": "Europe/Belgrade", "adaptive": True}
    ).json()
    mood = mock_check_in_models(fake)
    path = f"{base}/{entry['id']}"
    inspector = f"/api/demo/agent/check-ins/{action['id']}/{entry['id']}"
    return target, action, entry, path, inspector, mood


def test_check_in_and_brief_share_only_verified_results(guest):
    from tests.test_mood_reflection import answer, reflect, save

    client, fake, _ = guest
    target, action, entry, path, inspector, mood = open_check_in(client, fake)
    client.headers["X-Moodi-Agent"] = "1"
    fake.choices = ["read_check_ins", "open_today"]
    assert client.get(inspector).json() is None
    opened = client.post(path + "/prepare").json()
    assert opened["ai_preparation"]["status"] == "ready"
    first = client.get(inspector).json()
    assert first["goal"] == "record_mood" and first["status"] == "waiting_for_user", first
    assert first["events"][-1]["outcome"] == "rating_pending"
    assert fake.facts[-1]["observations"]["read_check_ins"]["count"] == 0
    assert client.post(path + "/prepare").json() == opened
    assert client.get(inspector).json() == first
    entry = save(
        client,
        path,
        entry,
        mood_value=4,
        scale_id=action["settings"]["configuration"]["scale"]["id"],
        current_step="reflection",
    )
    asked = reflect(client, path, entry)
    assert client.get(inspector).json()["events"][-1]["outcome"] == "reply_pending"
    mood.reply_kind = "finish"
    answered = answer(
        client, path, asked, "I stepped outside after calls and came back a little more alert."
    )
    finished = reflect(client, path, answered)
    snap = client.get(inspector).json()
    assert snap["events"][-1]["outcome"] == "check_in_pending", snap
    assert snap["status"] == "waiting_for_user"
    note = "Private session topic"
    reviewed = save(client, path, finished, session_note=note, current_step="review")
    summary = client.post(
        path + "/summary", json={"expected_revision": reviewed["revision"]}
    ).json()
    assert summary["ai_summary"]["status"] == "ready"
    assert client.get(inspector).json()["events"][-1]["outcome"] == "check_in_pending"
    payload = {
        "values": reviewed["values"],
        "expected_revision": reviewed["revision"],
        "idempotency_key": "demo-1",
    }
    assert client.post(path + "/confirm", json=payload).status_code == 200
    saved = client.get(inspector).json()
    assert saved["status"] == "completed"
    assert saved["events"][-1]["outcome"] == "note_saved"
    assert saved["run_id"] == first["run_id"]
    assert "stepped outside" not in json.dumps(saved)
    assert note not in json.dumps(saved)
    fake.choices = ["assess_patterns", "find_topics", "brief_topics"]
    request = {"recording_id": target["recording_id"], "time_zone": "Europe/Belgrade"}
    response = client.post("/api/pre-session-insights", json=request)
    assert response.status_code == 200, response.text
    url = "/api/demo/agent/briefs/" + target["recording_id"]
    brief = client.get(url, params={"brief_id": response.json()["brief_id"]}).json()
    assert brief["goal"] == "prepare_session" and brief["status"] == "completed", brief
    assert client.get(url + "?brief_id=old").json() is None
    assert brief["events"][-1]["outcome"] == "brief_ready"
    replan = next(e for e in brief["events"] if e["kind"] == "replan")
    assert brief["events"][replan["based_on"] - 1]["outcome"] == "limited_ratings"
    assert "brief_patterns" not in fake.facts[-1]["allowed"]
    assert "priority in discussion" in fake.prompts[-1]
    assert note not in json.dumps([fake.facts, brief])
    assert client.post("/api/pre-session-insights", json=request).json() == response.json()
    assert client.get(url).json() == brief


@pytest.mark.parametrize("opt_in", [True, False])
def test_check_in_planner_failure_or_opt_out_keeps_normal_opening(guest, opt_in):
    client, fake, _ = guest
    _, _, _, path, inspector, mood = open_check_in(client, fake)
    fake.choices = [RuntimeError("private provider text")]
    if opt_in:
        client.headers["X-Moodi-Agent"] = "1"
    assert client.post(path + "/prepare").json()["ai_preparation"]["status"] == "ready"
    assert len(mood.opening_calls) == 1
    snapshot = client.get(inspector).json()
    if opt_in:
        assert snapshot["status"] == "stopped"
        assert "private provider" not in json.dumps(snapshot)
    else:
        assert snapshot is None and not fake.facts


def test_competing_turns_cannot_overwrite_confirmation_or_cross_guests(guest):
    from uuid import UUID

    from app.services.agent_goals import GoalTrace, check_in_target

    client, fake, runner = guest
    target, action, entry, path, inspector, _ = open_check_in(client, fake)
    client.headers["X-Moodi-Agent"] = "1"
    scoped = check_in_target(runner, UUID(action["id"]), UUID(entry["id"]))
    slow = GoalTrace(runner, scoped)
    assert slow.begin()
    slow.call("open_today")
    response = client.post(
        path + "/confirm",
        json={
            "values": entry["values"]
            | {"mood_value": 5, "scale_id": action["settings"]["configuration"]["scale"]["id"]},
            "expected_revision": entry["revision"],
            "idempotency_key": "concurrent-1",
        },
    )
    assert response.status_code == 200, response.text
    saved = client.get(inspector).json()
    assert saved["events"][-1]["outcome"] == "entry_saved"
    assert saved["events"][-2]["state"] == "abandoned"
    slow.observe("opening_ready", wait="rating_pending")
    assert client.get(inspector).json() == saved
    with closing(TestClient(client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})) as second:
        open_workspace(second)
        assert second.get(inspector).status_code == 404
        assert second.get("/api/demo/agent/briefs/" + target["recording_id"]).status_code == 404
        assert second.get(RUNS + "/" + saved["run_id"]).status_code == 404


def test_brief_compares_distinct_days_only_within_a_scale(guest):
    from app.schemas.agent import BriefTarget
    from app.services.agent_goals import GoalTrace

    client, fake, runner = guest
    target, _ = sample(client)
    trace = GoalTrace(runner, BriefTarget(recording_id=target["recording_id"]))
    observations = [
        {"kind": "calculated_mood", "days_with_ratings": 2},
        {"kind": "calculated_mood", "days_with_ratings": 1},
    ]
    fake.choices = ["assess_patterns", "brief_experiences"]
    assert "Do not infer a mood trend" in trace.brief(observations, "sparse")
    assert "brief_patterns" not in fake.facts[-1]["allowed"]
    trace.observe("brief_ready")
    assert trace.snapshot().events[-3].kind == "replan"
    observations[0]["days_with_ratings"] = 3
    fake.choices = ["assess_patterns", "brief_patterns"]
    assert "same scale" in trace.brief(observations, "comparable")
    trace.observe("brief_ready")
    assert trace.snapshot("sparse") is None
    assert trace.snapshot("comparable").events[-3].kind == "decision"
