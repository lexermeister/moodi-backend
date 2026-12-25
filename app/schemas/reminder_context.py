from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from app.schemas.session_insights import StrictModel

type ReminderContextOutcome = Literal[
    "ready",
    "nothing_to_add",
    "not_configured",
    "timeout",
    "provider_error",
    "invalid_response",
    "not_confirmed",
]


# Structured output is written in schema order. The model finds the person's own words first and
# then says them like a friend. Only `text` is ever saved or shown.
class ReminderContextReply(StrictModel):
    reason: str | None = Field(max_length=300)
    text: str | None = Field(max_length=300)


class ReminderContextCheck(StrictModel):
    """A second opinion on a line the model wrote. It only returns answers, never wording."""

    same_meaning: bool
    nothing_added: bool
    names_nobody: bool
    kind: bool

    @property
    def confirmed(self) -> bool:
        return self.same_meaning and self.nothing_added and self.names_nobody and self.kind


class ReminderContextRecord(StrictModel):
    """The latest occurrence only. One without an outcome was interrupted and is not retried."""

    reminder_id: UUID
    recording_id: UUID
    fingerprint: str
    outcome: ReminderContextOutcome | None = None
    text: str | None = Field(default=None, min_length=1, max_length=160)

    @model_validator(mode="after")
    def validate_text(self) -> "ReminderContextRecord":
        if (self.outcome == "ready") != (self.text is not None):
            raise ValueError("Only a ready reminder context has text")
        return self
