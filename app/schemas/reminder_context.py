from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.schemas.session_insights import StrictModel

MAX_CONTEXT_ATTEMPTS = 2
type ReminderContextOutcome = Literal[
    "ready",
    "nothing_to_add",
    "not_configured",
    "timeout",
    "provider_error",
    "invalid_response",
]


# Structured output is written in schema order. The reason comes first, so the sentence can
# only build on words the model has already found in the agreement.
class ReminderContextReply(StrictModel):
    reason: str | None = Field(max_length=300)
    text: str | None = Field(max_length=160)


class ReminderContextRecord(StrictModel):
    """The latest occurrence only. An unfinished record is a provider request in progress."""

    reminder_id: UUID
    recording_id: UUID
    fingerprint: str
    provider_attempts: int = Field(ge=1, le=MAX_CONTEXT_ATTEMPTS)
    outcome: ReminderContextOutcome | None = None
    text: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def validate_text(self) -> "ReminderContextRecord":
        if (self.outcome == "ready") != (self.text is not None):
            raise ValueError("Only a ready reminder context has text")
        return self
