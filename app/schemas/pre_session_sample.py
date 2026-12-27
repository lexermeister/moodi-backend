from datetime import date
from typing import Annotated

from pydantic import Field, StringConstraints

from app.schemas.pre_session_facts import IntervalFacts
from app.schemas.pre_session_insights import BriefSectionKey, PreSessionBrief, SubmittedSections
from app.schemas.session_insights import StrictModel

type Note = Annotated[str, StringConstraints(strip_whitespace=True, max_length=600)]


class SampleEdits(StrictModel):
    expected_revision: int = Field(ge=1)
    reviewed_sections: SubmittedSections
    note: Note


class SampleLinkRequest(StrictModel):
    expected_revision: int = Field(ge=1)
    previous_link_id: str | None = Field(max_length=36)
    include_note: bool


class SampleLinkStatus(StrictModel):
    link_id: str
    expires_at: int
    active: bool
    includes_note: bool


class PatientSample(StrictModel):
    brief: PreSessionBrief
    note: Note = ""
    suggested_note: Note
    suggested_discussion: str
    link: SampleLinkStatus | None = None


class SampleSharedLink(StrictModel):
    sample: PatientSample
    url: str


class SharedReportSection(StrictModel):
    key: BriefSectionKey
    points: list[str]
    # Reviewed safety statements still present in the snapshot, not raw evidence or labels.
    priority_points: list[str] = Field(
        default_factory=list, max_length=4, exclude_if=lambda points: not points
    )


class SharedPreSessionReport(StrictModel):
    period_start: date
    period_end: date
    facts: IntervalFacts
    sections: list[SharedReportSection]
    note: Note | None = None
    # Some records were made by the demo controls. The page says so.
    simulated: bool = Field(default=False, exclude_if=lambda value: not value)
