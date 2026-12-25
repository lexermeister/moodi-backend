"""Optional live planner rehearsal on fictional fixtures, isolated from saved workspaces.

Run with uv run python -m scripts.evaluate_session_agent. Makes paid planner calls.
"""

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services.transcription import OpenAIReviewPlanner
from tests.test_agent import PlannerFixture, previous_session, review, sample, start
from tests.test_workspaces import ORIGIN, open_workspace


def rehearse(case: str, planner: OpenAIReviewPlanner, directory: Path) -> None:
    fixture = PlannerFixture()
    settings = Settings(
        _env_file=None,
        workspace_origin=ORIGIN,
        recordings_dir=directory,
        agent_inspector_enabled=True,
    )
    with TestClient(
        create_app(settings, fixture), base_url=ORIGIN, headers={"Origin": ORIGIN}
    ) as client:
        workspace = open_workspace(client)
        runner = client.app.state.workspace_registry.services[workspace].agent_runner
        runner.planner = planner
        if case != "new":
            previous_session(client, fixture, conflict=case == "conflict")
        target, result = sample(client)
        candidate = result["action_candidates"][0]
        assert candidate["configuration"]["input_kind"] == "numeric_0_10"
        assert not (candidate.get("suggested_schedule") or {}).get("duration_days")
        lookup = runner.tools.schedule
        times = []
        decide = planner.decide

        def timed_decision(*args, **kwargs):
            decision = decide(*args, **kwargs)
            times.append(monotonic() - began)
            return decision

        def schedule(match):
            if case == "interrupted":
                # Simulate the other tab through normal review writes during this read.
                review(client, target, result, skip=True)
            return lookup(match)

        began = monotonic()
        with (
            patch.object(planner, "decide", timed_decision),
            patch.object(runner.tools, "schedule", schedule),
        ):
            path = start(client, target)
        elapsed = monotonic() - began
        snap = client.get(path).json()
        decisions = [e["choice"] for e in snap["events"] if e["kind"] in {"decision", "replan"}]
        assert times and snap["status"] in {"completed", "waiting_for_user"}, (case, snap["status"])
        print(
            f"{case} · first decision {times[0]:.2f}s · total {elapsed:.2f}s · "
            f"{len(times)} calls · {' → '.join(decisions)}",
            flush=True,
        )
        if case == "interrupted":
            assert any(e["kind"] == "replan" for e in snap["events"])
            assert snap["events"][-1]["outcome"] == "rejected"
        else:
            assert (
                decisions[-1]
                == {"new": "review_setup", "reuse": "review_reuse", "conflict": "review_conflict"}[
                    case
                ]
            )
            review(client, target, result, skip=case == "conflict")
        assert client.post(path + "/recheck").json()["status"] == "completed"
        assert len(client.get("/api/actions").json()["actions"]) == 1


if __name__ == "__main__":
    config = Settings()
    if not config.openai_api_key:
        raise SystemExit("Configure the backend OpenAI key to rehearse.")
    live = OpenAIReviewPlanner(
        config.openai_api_key, config.openai_insights_model, config.openai_insights_reasoning_effort
    )
    with TemporaryDirectory(prefix="moodi-rehearsal-") as root:
        for history in ("new", "reuse", "conflict", "interrupted"):
            rehearse(history, live, Path(root) / history)
