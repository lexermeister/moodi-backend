"""Dated notes a person chose to keep between sessions."""

from datetime import date
from typing import Annotated
from uuid import UUID

from pydantic import AwareDatetime, Field, StringConstraints

from app.schemas.session_insights import StrictModel

# One full chat message, so a note always fits the message box when it is rewritten.
MAX_NOTE = 1500
type NoteText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_NOTE)
]
type NoteFeeling = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]


class JourneyNoteValues(StrictModel):
    text: NoteText
    feeling: NoteFeeling | None = None
    # Only the person turns this on, for their own preparation. It shares nothing.
    for_session: bool = False


class JourneyNote(JourneyNoteValues):
    id: UUID
    day: date
    created_at: AwareDatetime
    updated_at: AwareDatetime
    revision: int = Field(ge=1)


class UpdateJourneyNoteRequest(JourneyNoteValues):
    expected_revision: int = Field(ge=1)


class JourneyNoteList(StrictModel):
    notes: list[JourneyNote]
