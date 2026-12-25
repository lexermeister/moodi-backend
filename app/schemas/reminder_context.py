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


# The model only points at the person's own words. Moodi writes the sentence around them.
class ReminderContextReply(StrictModel):
    reason: str | None = Field(max_length=300)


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
