from datetime import date
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AwareDatetime, Field, field_validator

from app.schemas.session_insights import StrictModel

type BriefSectionKey = Literal["last_session", "since_last_session", "mood", "carry_forward"]
type RecapBullet = Annotated[str, Field(min_length=1, max_length=200)]


class PreSessionRequest(StrictModel):
    recording_id: UUID | None = None
    session_started_at: AwareDatetime | None = None
    time_zone: str = Field(min_length=1, max_length=100)

    @field_validator("time_zone")
    @classmethod
    def validate_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Use a valid IANA time zone") from error
        return value


class BriefSection(StrictModel):
    key: BriefSectionKey
    text: str = Field(min_length=1, max_length=650)
    bullets: list[RecapBullet] = Field(default_factory=list, max_length=3)


class GeneratedBriefSection(StrictModel):
    key: BriefSectionKey
    text: str | None = Field(min_length=1, max_length=650)
    bullets: list[RecapBullet] = Field(default_factory=list, max_length=3)
    evidence_ids: list[str] = Field(min_length=1, max_length=24)


class GeneratedPreSessionBrief(StrictModel):
    sections: list[GeneratedBriefSection] = Field(max_length=4)


class PreSessionBrief(StrictModel):
    session_date: date | None
    period_start: date
    period_end: date
    has_interval_records: bool
    sections: list[BriefSection] = Field(min_length=4, max_length=4)


class CachedPreSessionBrief(StrictModel):
    fingerprint: str
    brief: GeneratedPreSessionBrief
