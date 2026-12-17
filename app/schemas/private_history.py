from datetime import date, datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class Schedule(BaseModel):
    model_config = ConfigDict(extra="forbid")
    date: date
    time: str = Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")


class Note(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=64)
    note: str = Field(max_length=20000)


class LibraryItem(BaseModel):
    id: UUID
    duration_ms: int
    session_date: date
    created_at: datetime
