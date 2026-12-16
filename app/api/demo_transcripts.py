from datetime import date, timedelta

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.transcriptions import TranscriptionLanguage, TranscriptionResponse, TranscriptTurn
from app.services.demo_transcripts import DEMO_SESSION_DATE, DemoCase, save_demo_transcript
from app.services.recording_storage import RecordingStorageError
from app.services.transcript_store import TranscriptStorageError

router = APIRouter(tags=["demo"], include_in_schema=False)
logger = get_logger("api.demo_transcripts")


class DemoTranscriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case: DemoCase


class DemoTranscriptResponse(TranscriptionResponse):
    session_date: date


@router.post(
    "/demo/transcripts",
    response_model=DemoTranscriptResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_demo_transcript(
    payload: DemoTranscriptRequest, request: Request
) -> DemoTranscriptResponse:
    try:
        completed = save_demo_transcript(workspace_services(request).directory, payload.case)
    except (OSError, RecordingStorageError, TranscriptStorageError) as error:
        logger.error("demo_transcript_save_failed error_type=%s", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="The demo transcript could not be loaded.",
        ) from error
    return DemoTranscriptResponse(
        recording_id=completed.recording_id,
        text=completed.text,
        turns=[TranscriptTurn(role=turn.role, text=turn.text) for turn in completed.turns],
        languages=[TranscriptionLanguage(code="en")],
        model=completed.model,
        role_model=None,
        role_prompt_version=None,
        status="completed",
        completed_at=completed.completed_at,
        session_date=(
            completed.completed_at.date() - timedelta(days=2)
            if request.app.state.settings.workspace_origin
            else DEMO_SESSION_DATE
        ),
    )
