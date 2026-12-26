"""Demo controls for the fictional week. Only the guest workspace service includes these routes."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request

from app.api.pre_session_shares import report_errors
from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.demo_cycle import (
    AdvanceRequest,
    AdvanceResponse,
    DemoCycleState,
    ReportLink,
    ReportLinkRequest,
    ReportLinkState,
)
from app.services.actions import ActionError
from app.services.demo_cycle import DemoCycle, DemoCycleBlocked
from app.services.practice_attempts import PracticeAttemptError
from app.services.pre_session_shares import UnverifiedSampleText

router = APIRouter(prefix="/demo/cycle", tags=["demo"], include_in_schema=False)
report_router = APIRouter(prefix="/demo/cycle/report-link", include_in_schema=False)
logger = get_logger("api.demo_cycle")


def _cycle(request: Request) -> DemoCycle:
    return workspace_services(request).demo_cycle


def _run(control):
    try:
        return control()
    except DemoCycleBlocked as error:
        raise HTTPException(409, str(error)) from error
    except (ActionError, PracticeAttemptError) as error:
        logger.error("event=demo_control_failed error_type=%s", type(error).__name__)
        raise HTTPException(
            500, "The demo could not continue. Try again, or start over."
        ) from error


@router.get("")
def load_cycle(request: Request) -> DemoCycleState:
    return _run(_cycle(request).state)


@router.post("/advance")
def advance(payload: AdvanceRequest, request: Request) -> AdvanceResponse:
    return _run(lambda: _cycle(request).advance(payload.expected))


@router.post("/simulate")
def simulate_week(request: Request) -> DemoCycleState:
    return _run(_cycle(request).simulate_week)


@report_router.get("")
def report_link(
    payload: Annotated[ReportLinkRequest, Query()], request: Request
) -> ReportLinkState:
    links = request.app.state.demo_report_links
    with report_errors():
        shareable = links.shareable(workspace_services(request), payload)
    return ReportLinkState(shareable=shareable, link=links.status(request.state.workspace_id))


@report_router.post("", status_code=201)
def create_report_link(payload: ReportLinkRequest, request: Request) -> ReportLink:
    with report_errors():
        try:
            link, token = request.app.state.demo_report_links.create(
                workspace_services(request), request.state.workspace_id, payload
            )
        except UnverifiedSampleText as error:
            raise HTTPException(
                409,
                "This report uses something you entered or changed, so it stays in Moodi. "
                "You can share the fictional sample instead.",
            ) from error
    origin = str(request.app.state.settings.workspace_origin).rstrip("/")
    return ReportLink(**link.model_dump(), url=f"{origin}/pre-session-report#{token}")


@report_router.delete("/{link_id}", status_code=204)
def revoke_report_link(link_id: UUID, request: Request) -> None:
    request.app.state.demo_report_links.revoke(request.state.workspace_id, link_id)
