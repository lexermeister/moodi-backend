from contextlib import contextmanager
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request

from app.api.workspace_sessions import registry, workspace_services
from app.schemas.agent import AgentSnapshot, ReviewTarget
from app.services.actions import ActionError
from app.services.agent_tools import StaleDraft
from app.services.session_insights_review import InsightsReviewError
from app.services.workspaces import WorkspaceRegistry

router = APIRouter(prefix="/demo/agent", include_in_schema=False)


@contextmanager
def run_errors():
    try:
        yield
    except FileNotFoundError as error:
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
