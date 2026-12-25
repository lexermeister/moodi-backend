from contextlib import contextmanager
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response

from app.api.workspace_sessions import registry, workspace_services
from app.schemas.agent import AgentSnapshot, BriefTarget, ReviewTarget, WaveTarget
from app.schemas.wave import WaveReply, WaveTurn
from app.services.actions import ActionError, ActionNotFoundError
from app.services.agent_goals import GoalTrace, check_in_target
from app.services.agent_tools import StaleDraft
from app.services.session_insights_review import InsightsReviewError
from app.services.wave_agent import WaveAgent
from app.services.workspaces import WorkspaceRegistry

router = APIRouter(prefix="/demo/agent", include_in_schema=False)


@contextmanager
def run_errors():
    try:
        yield
    except (FileNotFoundError, ActionNotFoundError) as error:
        raise HTTPException(404, "Demo run unavailable") from error
    except StaleDraft as error:
        raise HTTPException(409, "Session changed") from error
    except (ActionError, InsightsReviewError, OSError, ValueError) as error:
        raise HTTPException(503, "Inspector unavailable") from error


def execute(workspaces: WorkspaceRegistry, workspace_id: str, run_id: UUID) -> None:
    with workspaces.use_active(workspace_id) as services:
        if services is not None:
            services.agent_runner.execute(run_id)


@router.post("/runs", status_code=202)
def start_run(payload: ReviewTarget, request: Request, tasks: BackgroundTasks) -> AgentSnapshot:
    with run_errors():
        snapshot, start = workspace_services(request).agent_runner.start(payload)
    if start:
        tasks.add_task(execute, registry(request), request.state.workspace_id, snapshot.run_id)
    return snapshot


@router.get("/runs/{run_id}")
def get_run(run_id: UUID, request: Request) -> AgentSnapshot:
    with run_errors():
        return workspace_services(request).agent_runner.get(run_id)


@router.post("/runs/{run_id}/recheck")
def recheck_run(run_id: UUID, request: Request) -> AgentSnapshot:
    with run_errors():
        return workspace_services(request).agent_runner.get(run_id, recheck=True)


@router.get("/check-ins/{action_id}/{entry_id}")
def check_in_trace(action_id: UUID, entry_id: UUID, request: Request) -> AgentSnapshot | None:
    with run_errors():
        runner = workspace_services(request).agent_runner
        return GoalTrace(runner, check_in_target(runner, action_id, entry_id)).snapshot()


@router.get("/briefs/{recording_id}")
def brief_trace(
    recording_id: UUID, request: Request, brief_id: str | None = None
) -> AgentSnapshot | None:
    with run_errors():
        runner = workspace_services(request).agent_runner
        trace = GoalTrace(runner, BriefTarget(recording_id=recording_id))
        return trace.snapshot(brief_id)


@router.post("/wave/{run_id}")
def wave_turn(run_id: UUID, payload: WaveTurn, request: Request, response: Response) -> WaveReply:
    services = workspace_services(request)
    if not getattr(services, "agent_runner", None):
        raise HTTPException(404, "Wave unavailable")
    agent = WaveAgent(services, run_id, payload)
    try:
        run = agent.reserve()
    except ValueError as error:
        raise HTTPException(409, "Wave already handled that message") from error
    response.headers["Cache-Control"] = "no-store"
    return agent.run_turn(run)


@router.get("/wave/{run_id}")
def wave_trace(run_id: UUID, request: Request, response: Response) -> AgentSnapshot | None:
    runner = getattr(workspace_services(request), "agent_runner", None)
    if not runner:
        raise HTTPException(404, "Wave unavailable")
    response.headers["Cache-Control"] = "no-store"
    with runner.lock:
        try:
            run = runner._read(run_id)
        except FileNotFoundError:
            return None
    return run.snapshot if isinstance(run.target, WaveTarget) else None


@contextmanager
def agent_operation(request: Request, *, recording_id=None, action_id=None, entry_id=None):
    """Opt in only for desktop guest requests with a verified fictional source."""
    trace = None
    runner = getattr(workspace_services(request), "agent_runner", None)
    if runner and request.headers.get("X-Moodi-Agent") == "1":
        try:
            if action_id and entry_id:
                trace = GoalTrace(runner, check_in_target(runner, action_id, entry_id))
            elif recording_id:
                trace = GoalTrace(runner, BriefTarget(recording_id=recording_id))
        except (ActionError, OSError, ValueError):
            pass
    try:
        yield trace
    except Exception:
        if trace:
            trace.stop()
        raise
