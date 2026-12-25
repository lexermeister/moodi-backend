from collections.abc import Iterator
from time import time

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel
from starlette.datastructures import State

from app.services.workspaces import WorkspaceRegistry, WorkspaceSession

router = APIRouter(tags=["workspace session"])
COOKIE = "__Host-moodi-workspace"
WORKSPACE_HEADER = "X-Moodi-Workspace"
CHANGED_HEADER = "X-Moodi-Workspace-Changed"


class WorkspaceSessionResponse(BaseModel):
    agent_inspector: bool = False
    workspace_id: str
    expires_at: int


def workspace_services(request: Request) -> State:
    if request.app.state.settings.workspace_origin or request.app.state.settings.private_mode:
        return request.state.workspace_services
    return request.app.state


def registry(request: Request) -> WorkspaceRegistry:
    return request.app.state.workspace_registry


def require_same_origin(request: Request) -> None:
    origin = request.app.state.settings.workspace_origin
    if request.headers.get("origin") != str(origin).rstrip("/"):
        raise HTTPException(status_code=403, detail="Open the workspace demo to continue.")


def use_workspace(request: Request) -> Iterator[None]:
    if request.method not in {"GET", "HEAD"}:
        require_same_origin(request)
    with registry(request).use(
        request.cookies.get(COOKIE), request.headers.get(WORKSPACE_HEADER)
    ) as (services, active_session):
        if services is None:
            raise HTTPException(
                status_code=409 if active_session else 401,
                detail="Reopen the demo to continue in your current workspace.",
                headers={CHANGED_HEADER: "1"},
            )
        request.state.workspace_id = request.headers[WORKSPACE_HEADER]
        request.state.workspace_services = services
        yield


def set_cookie(response: Response, session: WorkspaceSession, token: str) -> None:
    response.set_cookie(
        COOKIE,
        token,
        max_age=max(0, session.expires_at - int(time())),
        secure=True,
        httponly=True,
        samesite="lax",
    )


@router.post("/demo/session")
def open_session(request: Request, response: Response) -> WorkspaceSessionResponse:
    require_same_origin(request)
    session, token = registry(request).resume(request.cookies.get(COOKIE))
    set_cookie(response, session, token)
    return WorkspaceSessionResponse(
        workspace_id=session.workspace_id,
        expires_at=session.expires_at,
        agent_inspector=request.app.state.settings.agent_inspector_enabled,
    )


@router.get("/demo/session", dependencies=[Depends(use_workspace)], status_code=204)
def check_session() -> None:
    pass


@router.delete("/demo/data", status_code=204)
def restart_session(request: Request, response: Response) -> None:
    require_same_origin(request)
    result = registry(request).reset(
        request.cookies.get(COOKIE), request.headers.get(WORKSPACE_HEADER)
    )
    if result is None:
        raise HTTPException(
            status_code=409,
            detail="The demo workspace already changed. Reopen the demo to continue.",
            headers={CHANGED_HEADER: "1"},
        )
    set_cookie(response, *result)
