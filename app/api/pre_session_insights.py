from time import monotonic

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import ValidationError

from app.core.logging import get_logger
from app.schemas.pre_session_insights import PreSessionBrief, PreSessionRequest
from app.services.actions import ActionError, ActionNotFoundError
from app.services.activity_attempts import ActivityAttemptError
from app.services.practice_attempts import PracticeAttemptError
from app.services.pre_session_insights import BriefChangedError, BriefValidationError
from app.services.recording_storage import RecordingNotFoundError
from app.services.session_insights import (
    InsightsNotConfiguredError,
    InsightsProviderError,
    InsightsStorageError,
    InsightsTimeoutError,
)
from app.services.session_insights_review import InsightsReviewError

router = APIRouter(tags=["pre-session insights"])
logger = get_logger("api.pre_session_insights")


@router.post("/pre-session-insights", response_model=PreSessionBrief)
def generate_brief(
    payload: PreSessionRequest, request: Request, response: Response
) -> PreSessionBrief:
    started_at = monotonic()
    try:
        brief = request.app.state.pre_session_insights_service.generate(payload)
    except RecordingNotFoundError as error:
        raise HTTPException(404, "The previous session recording was not found.") from error
    except (BriefChangedError, ActionNotFoundError) as error:
        raise HTTPException(409, "Your records changed. Try opening the brief again.") from error
    except InsightsNotConfiguredError as error:
        raise HTTPException(503, "Pre-session insights are unavailable right now.") from error
    except InsightsProviderError as error:
        logger.warning(
            "event=pre_session_provider_failed recording_id=%s status_code=%s request_id=%s "
            "duration_ms=%s",
            payload.recording_id,
            error.status_code,
            error.request_id,
            round((monotonic() - started_at) * 1000),
        )
        if isinstance(error, InsightsTimeoutError):
            raise HTTPException(504, "The brief took too long to generate. Try again.") from error
        raise HTTPException(502, "Could not generate your brief. Try again.") from error
    except BriefValidationError as error:
        logger.warning(
            "event=pre_session_invalid recording_id=%s reason=%s duration_ms=%s",
            payload.recording_id,
            error.reason,
            round((monotonic() - started_at) * 1000),
        )
        raise HTTPException(502, "Could not verify the brief. Try again.") from error
    except (
        ActionError,
        ActivityAttemptError,
        PracticeAttemptError,
        InsightsReviewError,
        InsightsStorageError,
        OSError,
        ValidationError,
    ) as error:
        logger.error("event=pre_session_storage_failed recording_id=%s", payload.recording_id)
        raise HTTPException(500, "Could not load records for your brief. Try again.") from error
    response.headers["Cache-Control"] = "no-store"
    logger.info(
        "event=pre_session_ready recording_id=%s duration_ms=%s",
        payload.recording_id,
        round((monotonic() - started_at) * 1000),
    )
    return brief
