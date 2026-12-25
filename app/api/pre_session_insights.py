from contextlib import contextmanager
from time import monotonic
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import ValidationError

from app.api.agent import agent_operation
from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.pre_session_insights import (
    PreSessionBrief,
    PreSessionRequest,
    PreSessionReviewRequest,
)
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


@contextmanager
def _handle_record_errors(payload: PreSessionRequest):
    try:
        yield
    except RecordingNotFoundError as error:
        raise HTTPException(404, "The previous session recording was not found.") from error
    except (BriefChangedError, ActionNotFoundError) as error:
        raise HTTPException(
            409, "The brief or its records changed. Reload the brief and try again."
        ) from error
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
        raise HTTPException(500, "Could not access your brief. Try again.") from error


@router.get("/pre-session-insights", response_model=PreSessionBrief | None)
def load_brief(
    payload: Annotated[PreSessionRequest, Query()], request: Request, response: Response
) -> PreSessionBrief | None:
    with _handle_record_errors(payload):
        brief = workspace_services(request).pre_session_insights_service.load(payload)
    response.headers["Cache-Control"] = "no-store"
    return brief


@router.put("/pre-session-insights", response_model=PreSessionBrief)
def save_brief_review(
    payload: PreSessionReviewRequest, request: Request, response: Response
) -> PreSessionBrief:
    with _handle_record_errors(payload):
        brief = workspace_services(request).pre_session_insights_service.save_review(payload)
    response.headers["Cache-Control"] = "no-store"
    return brief


@router.post("/pre-session-insights", response_model=PreSessionBrief)
def generate_brief(
    payload: PreSessionRequest, request: Request, response: Response
) -> PreSessionBrief:
    started_at = monotonic()
    try:
        with (
            _handle_record_errors(payload),
            agent_operation(request, recording_id=payload.recording_id) as trace,
        ):
            brief = workspace_services(request).pre_session_insights_service.generate(
                payload, trace=trace
            )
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
    response.headers["Cache-Control"] = "no-store"
    logger.info(
        "event=pre_session_ready recording_id=%s duration_ms=%s",
        payload.recording_id,
        round((monotonic() - started_at) * 1000),
    )
    return brief
