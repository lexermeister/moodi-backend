"""The patient's own offer to keep the next session. Shared links never read any of this."""

from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response, status

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.next_session import NextSessionAnswer, NextSessionOffer
from app.services.next_session_offers import (
    NextSessionConflictError,
    NextSessionOffers,
    NextSessionStorageError,
)
from app.services.recording_storage import RecordingNotFoundError
from app.services.session_insights import InsightsStorageError
from app.services.session_insights_review import InsightsReviewError

router = APIRouter(prefix="/recordings", tags=["next session"])
logger = get_logger("api.next_session")


def _offers(request: Request, recording_id: UUID) -> NextSessionOffers:
    services = workspace_services(request)
    try:
        services.recording_storage.find(
            recording_id, include_demo=request.app.state.settings.demo_sources_enabled
        )
    except RecordingNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    return services.next_session_offers


def _unavailable(recording_id: UUID, error: Exception) -> HTTPException:
    logger.error(
        "Could not use the offered next session. | "
        "event=next_session_failed recording_id=%s error_type=%s",
        recording_id,
        type(error).__name__,
    )
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not load the next session")


@router.get("/{recording_id}/next-session")
def get_next_session(
    recording_id: UUID, request: Request, response: Response
) -> NextSessionOffer | None:
    response.headers["Cache-Control"] = "no-store"
    offers = _offers(request, recording_id)
    try:
        return offers.current(recording_id)
    except (InsightsStorageError, InsightsReviewError, NextSessionStorageError) as error:
        raise _unavailable(recording_id, error) from error


@router.put("/{recording_id}/next-session", status_code=status.HTTP_204_NO_CONTENT)
def answer_next_session(recording_id: UUID, payload: NextSessionAnswer, request: Request) -> None:
    """Remember that the offer was used or dismissed. This never saves an appointment."""
    offers = _offers(request, recording_id)
    try:
        offers.settle(recording_id, payload)
    except NextSessionConflictError as error:
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    except (InsightsStorageError, InsightsReviewError, NextSessionStorageError) as error:
        raise _unavailable(recording_id, error) from error
