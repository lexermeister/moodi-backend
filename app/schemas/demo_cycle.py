from datetime import date
from typing import Literal
from uuid import UUID

from pydantic import AwareDatetime, Field

from app.schemas.pre_session_insights import PreSessionRequest
from app.schemas.session_insights import StrictModel

type DemoStage = Literal["no_session", "own_recording", "review_plan", "ready", "week_done"]


class DemoCycleRecord(StrictModel):
    """Which sample session the controls follow, and which records they made."""

    recording_id: UUID
    time_zone: str
    session_date: date
    week_done: bool = False
    simulated_ids: list[UUID] = Field(default_factory=list)


class NextReminder(StrictModel):
    kind: Literal["check_in", "practice", "activity", "todo", "session"]
    action_id: UUID | None
    at: AwareDatetime


class DemoCycleState(StrictModel):
    stage: DemoStage
    # How far this workspace is ahead of real time. The app adds it to its own clock.
    offset_seconds: float
    recording_id: UUID | None = None
    reminders_available: bool
    next_reminder: NextReminder | None = None
    simulated_ids: list[UUID] = Field(default_factory=list)


class AdvanceRequest(StrictModel):
    # The reminder shown when the button was pressed, so a second press cannot skip one.
    expected: AwareDatetime


class AdvanceResponse(StrictModel):
    state: DemoCycleState
    # False when the reminder service chose not to send one, or could not prepare it.
    delivered: bool


class ReportLinkRequest(PreSessionRequest):
    recording_id: UUID
    brief_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    expected_revision: int = Field(ge=1)


class ReportLinkStatus(StrictModel):
    link_id: UUID
    expires_at: int
    # False when the link holds an earlier version of the report being asked about.
    current: bool = True


class ReportLinkState(StrictModel):
    # Whether all of the report comes from the demo's own sessions. Its wording doesn't matter.
    shareable: bool
    link: ReportLinkStatus | None


class ReportLink(ReportLinkStatus):
    url: str
