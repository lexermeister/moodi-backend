from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.session_insights_review import (
    SessionInsightsReviewRequest,
    SessionInsightsReviewResponse,
)
from app.services.recording_storage import RecordingNotFoundError, RecordingStorage
from app.services.session_insights_review import (
    InsightsReviewConflictError,
    InsightsReviewDraftNotFoundError,
    InsightsReviewNotFoundError,
    InsightsReviewStorageError,
    InsightsReviewValidationError,
    SessionInsightsReviewService,
)
from app.services.session_summary_pdf import SummaryPdfTextError, render_summary_pdf

router = APIRouter(prefix="/recordings", tags=["session insights review"])
logger = get_logger("api.session_insights_review")


def get_recording_storage(request: Request) -> RecordingStorage:
    return workspace_services(request).recording_storage


def get_review_service(request: Request) -> SessionInsightsReviewService:
    return workspace_services(request).session_insights_review_service


@router.get("/{recording_id}/insights/summary", response_model=SessionInsightsReviewResponse)
def get_current_summary(recording_id: UUID, request: Request) -> SessionInsightsReviewResponse:
    try:
        get_recording_storage(request).find(
            recording_id,
            include_demo=request.app.state.settings.demo_sources_enabled,
        )
        return get_review_service(request).current_summary(recording_id)
    except (
        RecordingNotFoundError,
        InsightsReviewDraftNotFoundError,
        InsightsReviewValidationError,
        InsightsReviewStorageError,
    ) as error:
        raise summary_read_error(recording_id, error) from error


@router.get("/{recording_id}/insights/summary.pdf", response_class=Response)
def download_summary(
    recording_id: UUID,
    request: Request,
    draft_id: Annotated[str, Query(min_length=1, max_length=128)],
    revision: Annotated[int, Query(ge=1)],
) -> Response:
    try:
        recording = get_recording_storage(request).find(
            recording_id,
            include_demo=request.app.state.settings.demo_sources_enabled,
        )
        summary, draft = get_review_service(request).summary_for_export(
            recording_id, draft_id, revision
        )
        session_date = (
            draft.session_date or datetime.fromtimestamp(recording.stat().st_mtime, UTC).date()
        )
        content = render_summary_pdf(summary, session_date, draft.result.coverage_note)
    except (
        RecordingNotFoundError,
        InsightsReviewDraftNotFoundError,
        InsightsReviewConflictError,
        InsightsReviewValidationError,
        InsightsReviewStorageError,
    ) as error:
        raise summary_read_error(recording_id, error) from error
    except SummaryPdfTextError as error:
        raise HTTPException(
            status_code=422,
            detail="The PDF cannot display some characters in this summary.",
        ) from error
    except Exception as error:
        logger.error(
            "Could not export a summary. | event=summary_pdf_failed recording_id=%s error_type=%s",
            recording_id,
            type(error).__name__,
        )
        raise HTTPException(status_code=502, detail="Could not prepare the summary PDF") from error

    filename = f"moodi-summary-{recording_id}-r{revision}.pdf"
    return Response(
        content,
        media_type="application/pdf",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


def summary_read_error(recording_id: UUID, error: Exception) -> HTTPException:
    if isinstance(error, RecordingNotFoundError):
        return HTTPException(status_code=404, detail=str(error))
    if isinstance(error, (InsightsReviewDraftNotFoundError, InsightsReviewConflictError)):
        return HTTPException(status_code=409, detail=str(error))
    if isinstance(error, InsightsReviewValidationError):
        return HTTPException(status_code=422, detail=str(error))
    logger.error(
        "Could not load the summary. | event=summary_load_failed recording_id=%s error_type=%s",
        recording_id,
        type(error).__name__,
    )
    return HTTPException(status_code=502, detail="Could not load the saved summary")


@router.get(
    "/{recording_id}/insights/review",
    response_model=SessionInsightsReviewResponse,
)
def get_session_insights_review(
    recording_id: UUID,
    request: Request,
) -> SessionInsightsReviewResponse:
    try:
        get_recording_storage(request).find(
            recording_id,
            include_demo=request.app.state.settings.demo_sources_enabled,
        )
        review = get_review_service(request).load(recording_id)
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except InsightsReviewNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except InsightsReviewDraftNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except InsightsReviewConflictError as error:
        logger.warning(
            "Cannot load the insights review because its source draft has changed. | "
            "event=insights_review_stale recording_id=%s",
            recording_id,
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except InsightsReviewStorageError as error:
        logger.error(
            "Could not load the saved session insights review from local storage. | "
            "event=insights_review_load_failed recording_id=%s error_type=%s cause_type=%s",
            recording_id,
            type(error).__name__,
            type(error.__cause__).__name__ if error.__cause__ else None,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not load reviewed session insights",
        ) from error

    logger.info(
        "Loaded the saved session insights review. | event=insights_review_loaded "
        "recording_id=%s draft_id=%s",
        recording_id,
        review.draft_id,
    )
    return review


@router.put(
    "/{recording_id}/insights/review",
    response_model=SessionInsightsReviewResponse,
)
def save_session_insights_review(
    recording_id: UUID,
    payload: SessionInsightsReviewRequest,
    request: Request,
) -> SessionInsightsReviewResponse:
    try:
        get_recording_storage(request).find(
            recording_id,
            include_demo=request.app.state.settings.demo_sources_enabled,
        )
        review = get_review_service(request).save(recording_id, payload)
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except InsightsReviewDraftNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except InsightsReviewConflictError as error:
        logger.warning(
            "Cannot save the insights review because its source draft has changed. | "
            "event=insights_review_conflict recording_id=%s",
            recording_id,
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except InsightsReviewValidationError as error:
        logger.warning(
            "Rejected the session insights review because validation failed. | "
            "event=insights_review_rejected recording_id=%s reason=%s",
            recording_id,
            error.reason,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(error),
        ) from error
    except InsightsReviewStorageError as error:
        logger.error(
            "Could not save the session insights review to local storage. | "
            "event=insights_review_save_failed recording_id=%s error_type=%s cause_type=%s",
            recording_id,
            type(error).__name__,
            type(error.__cause__).__name__ if error.__cause__ else None,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not save reviewed session insights",
        ) from error

    items = [item for section in review.sections for item in section.items]
    logger.info(
        "Saved the session summary and its item decisions. | "
        "event=insights_review_saved recording_id=%s draft_id=%s revision=%s status=%s "
        "retained_count=%s edited_count=%s removed_count=%s",
        recording_id,
        review.draft_id,
        review.revision,
        review.status,
        sum(item.disposition == "retained" for item in items),
        sum(item.disposition == "edited" for item in items),
        sum(item.disposition == "removed" for item in items),
    )
    return review
