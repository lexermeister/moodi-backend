from contextlib import contextmanager
from html import escape
from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import Field

from app.api.workspace_sessions import require_same_origin, workspace_services
from app.schemas.session_insights import StrictModel
from app.services.therapist_reviews import (
    Decision,
    PatientReview,
    ReviewConflict,
    ReviewerReview,
    ReviewUnavailable,
    TherapistReviews,
)
from app.services.therapist_snapshot import FictionalSessionRequired, ShareBlocked

patient_router = APIRouter(
    prefix="/recordings/{recording_id}/therapist-review", include_in_schema=False
)
reviewer_router = APIRouter(prefix="/therapist-review", include_in_schema=False)
assets = Path(__file__).resolve().parents[1] / "assets" / "therapist_review"
security_headers = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
    ),
}


class CreateLink(StrictModel):
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    link_id: str | None = Field(max_length=36)


class RevokeLink(StrictModel):
    link_id: str = Field(max_length=36)


class SharedLink(StrictModel):
    review: PatientReview
    url: str


class ReviewerDecision(StrictModel):
    decision: Decision


def review_store(request: Request) -> TherapistReviews:
    return request.app.state.therapist_reviews


@contextmanager
def review_errors():
    try:
        yield
    except (ReviewUnavailable, FictionalSessionRequired) as error:
        raise HTTPException(
            status_code=404,
            detail="This fictional review is unavailable.",
            headers=security_headers,
        ) from error
    except (ReviewConflict, ShareBlocked) as error:
        raise HTTPException(
            status_code=409,
            detail="The review changed. Refresh to continue.",
            headers=security_headers,
        ) from error


@patient_router.get("")
def patient_status(recording_id: UUID, request: Request) -> PatientReview:
    with review_errors():
        return review_store(request).patient_status(
            workspace_services(request), request.state.workspace_id, recording_id
        )


@patient_router.post("", status_code=201)
def create_link(recording_id: UUID, payload: CreateLink, request: Request) -> SharedLink:
    with review_errors():
        status, token = review_store(request).create(
            workspace_services(request),
            request.state.workspace_id,
            recording_id,
            payload.version,
            payload.link_id,
        )
    origin = str(request.app.state.settings.workspace_origin).rstrip("/")
    return SharedLink(review=status, url=f"{origin}/therapist-review#{token}")


@patient_router.delete("")
def revoke_link(recording_id: UUID, payload: RevokeLink, request: Request) -> PatientReview:
    with review_errors():
        return review_store(request).revoke(
            workspace_services(request), request.state.workspace_id, recording_id, payload.link_id
        )


@reviewer_router.api_route("", methods=["GET", "HEAD"], response_class=HTMLResponse)
def page(request: Request) -> HTMLResponse:
    origin = str(request.app.state.settings.workspace_origin).rstrip("/")
    review_url = escape(f"{origin}/therapist-review")
    metadata = (
        f'<meta property="og:url" content="{review_url}">\n'
        f'  <meta property="og:image" content="{review_url}/preview.png">'
    )
    html = (assets / "index.html").read_text(encoding="utf-8")
    html = html.replace("<!-- review preview URLs -->", metadata, 1)
    return HTMLResponse(html, headers=security_headers)


@reviewer_router.api_route("/preview.png", methods=["GET", "HEAD"])
def preview_image() -> FileResponse:
    return FileResponse(assets / "preview.png", media_type="image/png", headers=security_headers)


@reviewer_router.get("/review.css")
def stylesheet() -> FileResponse:
    return FileResponse(assets / "review.css", media_type="text/css", headers=security_headers)


@reviewer_router.get("/review.js")
def script() -> FileResponse:
    return FileResponse(
        assets / "review.js", media_type="text/javascript", headers=security_headers
    )


@reviewer_router.post("/snapshot", dependencies=[Depends(require_same_origin)])
def reviewer_snapshot(request: Request) -> ReviewerReview:
    with review_errors():
        return review_store(request).reviewer(request.headers.get("X-Moodi-Review", ""))


@reviewer_router.post("/decision", dependencies=[Depends(require_same_origin)])
def reviewer_decision(payload: ReviewerDecision, request: Request) -> ReviewerReview:
    with review_errors():
        return review_store(request).reviewer(
            request.headers.get("X-Moodi-Review", ""), payload.decision
        )
