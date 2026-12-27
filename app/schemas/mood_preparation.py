from datetime import date, datetime
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from app.schemas.crisis import CrisisSupport
from app.schemas.session_insights import StrictModel

MAX_REFLECTION_QUESTIONS = 5
MAX_SUMMARY_LENGTH = 450
MAX_QUESTION_LENGTH = 240


class OpenDailyMoodRequest(StrictModel):
    time_zone: str = Field(min_length=1, max_length=120)
    adaptive: bool = False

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


type MoodSupport = Literal["self_harm", "urgent_self_harm", "medication_change"]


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
    support: CrisisSupport | None = Field(default=None, exclude_if=lambda value: value is None)
    sources: list[MoodContextReference] = Field(default_factory=list)
    failure_reason: MoodPreparationFailure | None = None
    last_failure_reason: MoodPreparationFailure | None = None
    last_validation_reason: MoodValidationReason | None = None
    provider_attempts: int = Field(default=0, ge=0)


class PrepareMoodReflectionRequest(StrictModel):
    expected_revision: int = Field(ge=1)
    retry: bool = False


class MoodReflectionAnswer(StrictModel):
    question_id: UUID | None = None
    question: str | None = Field(default=None, min_length=1, max_length=MAX_QUESTION_LENGTH)
    answer: str = Field(min_length=1, max_length=750)

    @field_validator("answer")
    @classmethod
    def nonblank_answer(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Write something before submitting a reflection answer")
        return value.strip()

    @model_validator(mode="after")
    def validate_question_pair(self) -> "MoodReflectionAnswer":
        if (self.question is None) != (self.question_id is None):
            raise ValueError("A reflection question needs its saved identifier")
        return self


class MoodReflectionReply(StrictModel):
    # Moodi no longer suggests a note, but drafts and entries saved before that still hold one.
    kind: Literal["question", "note", "finish"]
    text: str | None = Field(max_length=MAX_QUESTION_LENGTH)
    source_ids: list[str] = Field(max_length=4)


# Structured output is written in schema order. List this as the last base class to put support
# first, so the model decides on safety before it writes anything the person will read.
class MoodSafetyCheck(StrictModel):
    support: MoodSupport | None = None


class MoodReason(StrictModel):
    """The approved words that say why someone keeps this check-in. Only the app reads them."""

    source_id: str
    quote: str = Field(min_length=1, max_length=600)


class MoodReasonCheck(StrictModel):
    reason: MoodReason | None = None


# Safety is settled first, then the reason, then the words that use it.
class GeneratedMoodOpening(MoodOpening, MoodReasonCheck, MoodSafetyCheck):
    introduction: str | None = Field(max_length=700)


class GeneratedMoodReflection(MoodReflectionReply, MoodSafetyCheck):
    kind: Literal["question", "finish"]
    answer_excerpt: str | None = Field(default=None, max_length=160)
    follow_up_reason: str | None = Field(default=None, max_length=160)


class MoodReflection(StrictModel):
    status: Literal["pending", "ready", "unavailable"]
    generation_id: UUID
    started_at: datetime
    model: str
    reply: MoodReflectionReply | None = None
    support: CrisisSupport | None = Field(default=None, exclude_if=lambda value: value is None)
    sources: list[MoodContextReference] = Field(default_factory=list)


class PrepareMoodSummaryRequest(StrictModel):
    expected_revision: int = Field(ge=1)
    retry: bool = False
    check_support_only: bool = False


class GeneratedMoodSummary(MoodSafetyCheck):
    text: str | None = Field(max_length=MAX_SUMMARY_LENGTH)


class MoodSummary(StrictModel):
    status: Literal["pending", "ready", "unavailable"]
    generation_id: UUID
    started_at: datetime
    text: str | None = Field(default=None, min_length=1, max_length=MAX_SUMMARY_LENGTH)
    support: CrisisSupport | None = Field(default=None, exclude_if=lambda value: value is None)
