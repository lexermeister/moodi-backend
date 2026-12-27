from datetime import date
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import AfterValidator, AwareDatetime, Field, StringConstraints, field_validator

from app.schemas.pre_session_facts import IntervalFacts
from app.schemas.session_insights import StrictModel

type BriefSectionKey = Literal["last_session", "since_last_session", "mood", "carry_forward"]
type RecapBullet = Annotated[str, Field(min_length=1, max_length=200)]
type ReviewedPoint = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)
]
type ReviewedSections = dict[BriefSectionKey, Annotated[list[ReviewedPoint], Field(max_length=20)]]


def limit_reviewed_recap(sections: ReviewedSections) -> ReviewedSections:
    if len(sections.get("last_session", [])) > 3:
        raise ValueError("Keep up to three points in the last-session recap")
    return sections


type SubmittedSections = Annotated[ReviewedSections, AfterValidator(limit_reviewed_recap)]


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
    bullets: list[RecapBullet] = Field(default_factory=list, max_length=4)
    priority_count: int = Field(default=0, ge=0, le=4, exclude_if=lambda count: count == 0)

    def retained_priority_points(self, points: list[str]) -> list[str]:
        # The patient may remove or edit their generated safety statement. Never restore
        # original words through the share metadata or classify an edited statement anew.
        return [point for point in self.bullets[: self.priority_count] if point in points]


class GeneratedBriefSection(StrictModel):
    key: BriefSectionKey
    text: str | None = Field(min_length=1, max_length=650)
    bullets: list[RecapBullet] = Field(default_factory=list, max_length=4)
    evidence_ids: list[str] = Field(min_length=1, max_length=24)


class WrittenBriefSection(GeneratedBriefSection):
    key: Literal["last_session", "since_last_session", "mood"]


class DiscussionPoint(StrictModel):
    # Structured output is written in order, so a point starts from its records.
    evidence_ids: list[str] = Field(min_length=1, max_length=8)
    text: RecapBullet


class KeyInsight(StrictModel):
    # A homework point names the reviewed agreement it follows through. Safety concerns
    # stand on the patient's report, not on an invented commitment.
    kind: Literal["homework", "safety"]
    agreement_id: str | None
    evidence_ids: list[str] = Field(min_length=1, max_length=6)
    text: RecapBullet


class GeneratedPreSessionBrief(StrictModel):
    """What the model writes. Each point to discuss names its own records."""

    sections: list[WrittenBriefSection] = Field(max_length=3)
    key_insights: list[KeyInsight] = Field(default_factory=list, max_length=4)
    discussion: list[DiscussionPoint] = Field(default_factory=list, max_length=3)


class SavedBriefSection(GeneratedBriefSection):
    priority_count: int = Field(default=0, ge=0, le=4, exclude_if=lambda count: count == 0)


class SavedPreSessionBrief(StrictModel):
    sections: list[SavedBriefSection] = Field(max_length=4)


class PreSessionBrief(StrictModel):
    session_date: date | None
    period_start: date
    period_end: date
    has_interval_records: bool
    facts: IntervalFacts
    sections: list[BriefSection] = Field(min_length=4, max_length=4)
    brief_id: str
    revision: int = Field(ge=1)
    reviewed_sections: ReviewedSections = Field(default_factory=dict)


class PreSessionReviewRequest(PreSessionRequest):
    brief_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_revision: int = Field(ge=1)
    reviewed_sections: SubmittedSections


class CachedPreSessionBrief(StrictModel):
    fingerprint: str
    brief: SavedPreSessionBrief
    revision: int = Field(default=1, ge=1)
    reviewed_sections: ReviewedSections = Field(default_factory=dict)
