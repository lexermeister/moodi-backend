from datetime import date, timedelta
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.reminders import ReminderTiming
from app.schemas.transcriptions import TranscriptionLanguage, TranscriptionResponse, TranscriptTurn
from app.services.actions import ActionError
from app.services.demo_transcripts import (
    DEMO_SESSION_DATE,
    MAYA_CASE,
    DemoCase,
    save_demo_transcript,
)
from app.services.recording_storage import RecordingStorageError
from app.services.transcript_store import TranscriptStorageError

router = APIRouter(tags=["demo"], include_in_schema=False)
logger = get_logger("api.demo_transcripts")


class DemoTranscriptRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    case: DemoCase
    # Maya's dates are written for the day it is where the demo is shown.
    time_zone: str = Field(default="UTC", min_length=1, max_length=120)

    @field_validator("time_zone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        return ReminderTiming.valid_zone(value)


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
    services = workspace_services(request)
    session_date, now = DEMO_SESSION_DATE, None
    if services.demo_clock:
        now = services.demo_clock.now()
        session_date = (
            now.astimezone(ZoneInfo(payload.time_zone)).date()
            if payload.case == MAYA_CASE
            else now.date() - timedelta(days=2)
        )
    try:
        completed = save_demo_transcript(
            services.directory, payload.case, session_day=session_date, now=now
        )
        if services.demo_cycle and payload.case == MAYA_CASE:
            services.demo_cycle.start(completed.recording_id, payload.time_zone, session_date)
    except (ActionError, OSError, RecordingStorageError, TranscriptStorageError) as error:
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
        session_date=session_date,
    )
