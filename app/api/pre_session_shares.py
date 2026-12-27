from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse

from app.api.therapist_reviews import security_headers
from app.api.workspace_sessions import require_same_origin, workspace_services
from app.schemas.pre_session_sample import (
    PatientSample,
    SampleEdits,
    SampleLinkRequest,
    SampleSharedLink,
    SharedPreSessionReport,
)
from app.services.pre_session_shares import ReportChanged, ReportUnavailable, UnverifiedSampleText
from app.services.therapist_snapshot import FictionalSessionRequired

patient_router = APIRouter(prefix="/pre-session-samples/{recording_id}", include_in_schema=False)
public_router = APIRouter(prefix="/pre-session-report", include_in_schema=False)
assets = Path(__file__).resolve().parents[1] / "assets" / "pre_session_report"


@contextmanager
def report_errors():
    try:
        yield
    except (ReportUnavailable, FictionalSessionRequired) as error:
        raise HTTPException(404, "This fictional report is unavailable.") from error
    except ReportChanged as error:
        raise HTTPException(
            409, "The report or its link changed. Reload it and try again."
        ) from error
    except UnverifiedSampleText as error:
        raise HTTPException(
            409,
            "Use the supplied fictional wording to share this report. "
            "Your own edits stay in Moodi.",
        ) from error


@patient_router.get("")
def load_sample(recording_id: UUID, request: Request) -> PatientSample | None:
    with report_errors():
        return request.app.state.pre_session_shares.sample(
            workspace_services(request), request.state.workspace_id, recording_id
        )


@patient_router.post("")
def create_sample(recording_id: UUID, request: Request) -> PatientSample:
    with report_errors():
        return request.app.state.pre_session_shares.sample(
            workspace_services(request), request.state.workspace_id, recording_id, create=True
        )


@patient_router.put("")
def save_sample(recording_id: UUID, payload: SampleEdits, request: Request) -> PatientSample:
    with report_errors():
        return request.app.state.pre_session_shares.edit(
            workspace_services(request), request.state.workspace_id, recording_id, payload
        )


@patient_router.post("/link", status_code=201)
def create_link(
    recording_id: UUID, payload: SampleLinkRequest, request: Request
) -> SampleSharedLink:
    with report_errors():
        sample, token = request.app.state.pre_session_shares.create_link(
            workspace_services(request), request.state.workspace_id, recording_id, payload
        )
    origin = str(request.app.state.settings.workspace_origin).rstrip("/")
    return SampleSharedLink(sample=sample, url=f"{origin}/pre-session-report#{token}")


@patient_router.delete("/link/{link_id}")
def revoke_link(recording_id: UUID, link_id: UUID, request: Request) -> PatientSample:
    with report_errors():
        return request.app.state.pre_session_shares.revoke(
            workspace_services(request), request.state.workspace_id, recording_id, str(link_id)
        )


@public_router.get("")
def report_page() -> FileResponse:
    return FileResponse(assets / "index.html", media_type="text/html", headers=security_headers)


@public_router.get("/report.css")
def report_css() -> FileResponse:
    return FileResponse(assets / "report.css", media_type="text/css", headers=security_headers)


@public_router.get("/report.js")
def report_js() -> FileResponse:
    return FileResponse(
        assets / "report.js", media_type="text/javascript", headers=security_headers
    )


@public_router.post("/snapshot", dependencies=[Depends(require_same_origin)])
def report_snapshot(request: Request) -> SharedPreSessionReport:
    token = request.headers.get("X-Moodi-Report", "")
    with report_errors():
        try:
            return request.app.state.pre_session_shares.read_link(token)
        except ReportUnavailable:
            return request.app.state.demo_report_links.read_link(token)
