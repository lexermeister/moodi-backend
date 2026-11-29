from datetime import date, datetime
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator

from app.schemas.session_insights import StrictModel


class OpenDailyMoodRequest(StrictModel):
    time_zone: str = Field(min_length=1, max_length=120)

    @field_validator("time_zone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as error:
            raise ValueError("Choose a valid IANA timezone") from error
        return value


class PrepareMoodRequest(StrictModel):
    retry: bool = False


type MoodPreparationFailure = Literal[
    "not_configured",
    "timeout",
    "provider_error",
    "invalid_response",
    "context_error",
]

type MoodValidationReason = Literal[
    "invalid_opening_evidence",
    "invalid_question_targets",
    "invalid_question_evidence",
    "empty_opening",
    "invalid_dates",
    "unstable_dates",
    "unknown",
]


type MoodQuestionTarget = Literal[
    "mood",
    "energy",
    "sleep_quality",
    "motivation",
    "feelings",
    "intensity",
    "context",
    "thoughts",
    "actions_taken",
]


class MoodQuestion(StrictModel):
    target: MoodQuestionTarget
    text: str = Field(min_length=1, max_length=400)
    source_ids: list[str] = Field(max_length=6)


class MoodOpening(StrictModel):
    introduction: str = Field(min_length=1, max_length=700)
    reflection_prompt: str | None = Field(max_length=300)
    source_ids: list[str] = Field(max_length=6)
    questions: list[MoodQuestion] = Field(default_factory=list, max_length=9)


class MoodContextReference(StrictModel):
    id: str
    kind: Literal["agreement", "reviewed_insight", "mood_entry", "activity", "practice"]
    version: str
    date: date | None


class MoodPreparation(StrictModel):
    status: Literal["pending", "ready", "unavailable"]
    generation_id: UUID
    started_at: datetime
    generated_at: datetime | None = None
    model: str
    prompt_version: str = "v2"
    opening: MoodOpening | None = None
    sources: list[MoodContextReference] = Field(default_factory=list)
    failure_reason: MoodPreparationFailure | None = None
    last_failure_reason: MoodPreparationFailure | None = None
    last_validation_reason: MoodValidationReason | None = None
    provider_attempts: int = Field(default=0, ge=0)
