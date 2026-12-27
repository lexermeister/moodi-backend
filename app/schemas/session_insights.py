from datetime import date, datetime, timedelta
from datetime import date as CalendarDate
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, model_validator

type InsightVariant = Literal["P01", "P02", "P03"]
type MoodMeasurement = Literal["mood", "energy", "sleep_quality", "motivation"]
type InsightSectionKey = Literal[
    "today_focus",
    "key_takeaways",
    "explored_practised",
    "agreements",
    "additional_topics",
    "next_time",
]


type Weekday = Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
WEEKDAYS: tuple[Weekday, ...] = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SessionInsightsRequest(StrictModel):
    session_date: date | None = None


class InsightFact(StrictModel):
    id: str
    kind: Literal[
        "topic",
        "client_report",
        "therapist_statement",
        "practice",
        "response",
        "goal",
        "decision",
        "open_question",
        "prior_record",
    ]
    text: str
    source_ids: list[str]


class MoodScaleDefinition(StrictModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, serialize_by_alias=True)

    id: str = Field(min_length=1, max_length=120)
    construct_name: Literal["overall_day_mood"] = Field(alias="construct")
    minimum: Literal[0]
    maximum: Literal[10]
    minimum_label: str = Field(min_length=1, max_length=80)
    maximum_label: str = Field(min_length=1, max_length=80)
    direction: Literal["low_to_high"]
    version: str = Field(min_length=1, max_length=40)


class RecordMoodConfiguration(StrictModel):
    input_kind: Literal["numeric_0_10", "label"]
    context_enabled: bool = False
    scale: MoodScaleDefinition | None = None
    scale_origin: Literal["session", "moodi_default"] | None = None

    @model_validator(mode="after")
    def validate_scale(self) -> "RecordMoodConfiguration":
        if self.input_kind == "numeric_0_10" and self.scale is None:
            raise ValueError("Numeric mood configuration requires scale metadata")
        if self.input_kind == "numeric_0_10" and self.scale_origin is None:
            self.scale_origin = "session"
        if self.input_kind == "label" and self.scale is not None:
            raise ValueError("Label mood configuration cannot include a numeric scale")
        if self.input_kind == "label" and self.scale_origin is not None:
            raise ValueError("Label mood configuration cannot include a scale origin")
        return self


class SuggestedSchedule(StrictModel):
    """When the model thinks the client agreed to do this. The client reviews every value.

    The model fills these in order, so it settles whether a time is needed before choosing one,
    and looks for an interval before listing weekdays.
    """

    # Mood suggestions saved before prompt v0.14.0 have only the time, timezone and duration.
    date: CalendarDate | None = Field(default=None, exclude_if=lambda value: value is None)
    time_required: bool = Field(default=False, exclude_if=lambda value: not value)
    time: str | None = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    time_zone: str | None
    every_days: int | None = Field(
        default=None, ge=2, le=30, exclude_if=lambda value: value is None
    )
    days: list[Weekday] = Field(default_factory=list, exclude_if=lambda value: not value)
    duration_days: int | None = Field(ge=1, le=365)

    @model_validator(mode="after")
    def repair(self) -> "SuggestedSchedule":
        # One slip should not cost the client the whole summary.
        if self.time_zone is not None:
            try:
                ZoneInfo(self.time_zone)
            except (ZoneInfoNotFoundError, ValueError):
                self.time_zone = None
        if self.date and self.date.year in (1, 9999):
            self.date = None
        if self.days:
            self.days = [day for day in WEEKDAYS if day in self.days]
            while self.date and WEEKDAYS[self.date.weekday()] not in self.days:
                self.date += timedelta(days=1)
            # "Every two weeks, on Mondays" can come back as both. The day is then only the start.
            whole_weeks = self.every_days in (14, 21, 28) and len(self.days) == 1
            if self.every_days and (whole_weeks or len(self.days) == 7):
                self.days = []
            else:
                self.every_days = None
        return self


class RecordMoodCandidate(StrictModel):
    what_to_record: list[MoodMeasurement] = Field(default_factory=lambda: ["mood"])
    id: str
    type: Literal["record_mood"]
    state: Literal["review_ready"]
    actor: Literal["client"]
    exact_task: str
    source_excerpt: str
    frequency: str | None
    timing: str | None
    reference_period: str | None
    start_date: date | None
    end_date: date | None
    duration_days: Literal[14] = 14
    suggested_schedule: SuggestedSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    configuration: RecordMoodConfiguration | None
    unknowns: list[str]
    source_ids: list[str]

    @model_validator(mode="after")
    def validate_review_state(self) -> "RecordMoodCandidate":
        if "mood" not in self.what_to_record:
            raise ValueError("Suggested measurements must include Mood")
        if len(set(self.what_to_record)) != len(self.what_to_record):
            raise ValueError("Suggested measurements must be unique")
        if self.state == "review_ready" and (
            self.configuration is None
            or not self.frequency
            or not self.reference_period
            or self.unknowns
        ):
            raise ValueError("Review-ready mood candidate is incomplete")
        duration = self.suggested_schedule.duration_days if self.suggested_schedule else None
        if (
            duration is not None
            and self.start_date
            and self.end_date
            and (self.end_date - self.start_date).days + 1 != duration
        ):
            raise ValueError("Suggested dates must match the agreed mood duration")
        return self


class ActivityMention(StrictModel):
    label: str = Field(min_length=1, max_length=200)
    source_ids: list[str] = Field(min_length=1)


class EnjoyableActivityCandidate(StrictModel):
    id: str
    type: Literal["do_enjoyable_or_meaningful_activity"]
    state: Literal["review_ready"]
    actor: Literal["client"]
    exact_task: str = Field(min_length=1, max_length=1000)
    assignment_kind: Literal["general", "specific"]
    agreed_activity: str | None = Field(default=None, max_length=200)
    activity_mentions: list[ActivityMention] = Field(default_factory=list)
    frequency: str | None = Field(default=None, max_length=200)
    timing: str | None = Field(default=None, max_length=200)
    reference_period: str | None = Field(default=None, max_length=200)
    source_excerpt: str
    source_ids: list[str] = Field(min_length=1)
    suggested_schedule: SuggestedSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def validate_assignment(self) -> "EnjoyableActivityCandidate":
        if (self.assignment_kind == "specific") != bool(self.agreed_activity):
            raise ValueError("A specific assignment requires an agreed activity")
        return self


class PracticeCandidate(StrictModel):
    id: str
    type: Literal["practise_relaxation_breathing"]
    state: Literal["review_ready"]
    actor: Literal["client"]
    exact_task: str = Field(min_length=1, max_length=1000)
    technique: str | None = Field(default=None, max_length=500)
    resource_url: str | None = Field(default=None, max_length=2000)
    duration_minutes: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    repetitions: str | None = Field(default=None, max_length=200)
    limits: str | None = Field(default=None, max_length=1000)
    frequency: str | None = Field(default=None, max_length=200)
    timing: str | None = Field(default=None, max_length=200)
    source_excerpt: str
    source_ids: list[str] = Field(min_length=1)
    suggested_schedule: SuggestedSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class TodoCandidate(StrictModel):
    id: str
    type: Literal["todo"]
    state: Literal["review_ready"]
    actor: Literal["client"]
    title: str | None = Field(
        default=None, min_length=1, max_length=44, exclude_if=lambda value: value is None
    )
    extracted_task: str | None = Field(
        default=None, min_length=1, max_length=1000, exclude_if=lambda value: value is None
    )
    preserve_task_details: bool = Field(default=False, exclude_if=lambda value: not value)
    exact_task: str = Field(min_length=1, max_length=1000)
    timing: str | None = Field(max_length=200)
    source_excerpt: str
    source_ids: list[str] = Field(min_length=1)
    suggested_schedule: SuggestedSchedule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


TODO_POINT_LENGTH = 160


class TodoPoint(StrictModel):
    label: Literal["Before", "After", "Write down", "Keep in mind", "If it doesn't come up"]
    text: str = Field(min_length=1, max_length=TODO_POINT_LENGTH)


class TodoWording(StrictModel):
    candidate_id: str
    decision: Literal["keep", "omit"]
    title: str | None = Field(max_length=44)
    brief: str | None = Field(max_length=240)
    points: list[TodoPoint] = Field(default_factory=list, max_length=3)
    behavior_source_id: str | None
    behavior_excerpt: str | None = Field(max_length=350)

    @model_validator(mode="after")
    def validate_wording(self) -> "TodoWording":
        wording_fields = (self.title, self.brief, self.behavior_source_id, self.behavior_excerpt)
        if self.decision == "omit":
            if any(value is not None for value in wording_fields):
                raise ValueError("Omitted To-dos must have null wording and evidence")
        elif not all(value and value.strip() for value in wording_fields):
            raise ValueError("Kept To-dos need wording and evidence of the behavior")
        return self


class TodoWordingResult(StrictModel):
    tasks: list[TodoWording]


type ActionCandidate = (
    RecordMoodCandidate | EnjoyableActivityCandidate | PracticeCandidate | TodoCandidate
)


class InsightBullet(StrictModel):
    text: str
    fact_ids: list[str]
    candidate_ids: list[str]
    module: (
        Literal[
            "practice_details",
            "progress_and_barriers",
            "ideas_not_agreed",
            "details_to_clarify",
            "coverage",
        ]
        | None
    )


class InsightSection(StrictModel):
    key: InsightSectionKey
    heading: str
    bullets: list[InsightBullet]


class InsightReviewFlag(StrictModel):
    code: Literal[
        "source_gap",
        "unclear_speaker",
        "ambiguous_agreement",
        "missing_action_detail",
        "conflicting_source",
        "unsupported_session_type",
        "safety_sensitive_content",
    ]
    detail: str
    source_ids: list[str]
    candidate_ids: list[str]


class NextSession(StrictModel):
    """The next appointment as agreed in the session. It is only a proposal for the client."""

    date: CalendarDate
    time: str | None = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    source_excerpt: str
    source_ids: list[str]


class SessionInsightsResult(StrictModel):
    session_id: str
    source_version: str
    status: Literal["draft", "insufficient_source"]
    coverage_note: str | None
    primary_variant: InsightVariant | None
    secondary_variant: InsightVariant | None
    selection_note: str | None
    mood_tracking_declined: bool = Field(default=False, exclude_if=lambda value: not value)
    facts: list[InsightFact]
    action_candidates: list[ActionCandidate]
    sections: list[InsightSection]
    review_flags: list[InsightReviewFlag]
    # Summaries saved before prompt v0.15.0 do not have this.
    next_session: NextSession | None = Field(default=None, exclude_if=lambda value: value is None)


class InsightDraftBullet(InsightBullet):
    item_id: str


class InsightDraftSection(StrictModel):
    key: InsightSectionKey
    heading: str
    bullets: list[InsightDraftBullet]


class SessionInsightsDraftResult(StrictModel):
    session_id: str
    source_version: str
    status: Literal["draft", "insufficient_source"]
    coverage_note: str | None
    primary_variant: InsightVariant | None
    secondary_variant: InsightVariant | None
    selection_note: str | None
    mood_tracking_declined: bool = Field(default=False, exclude_if=lambda value: not value)
    facts: list[InsightFact]
    action_candidates: list[ActionCandidate]
    sections: list[InsightDraftSection]
    review_flags: list[InsightReviewFlag]
    next_session: NextSession | None = Field(default=None, exclude_if=lambda value: value is None)


class SessionInsightsResponse(StrictModel):
    recording_id: UUID
    draft_id: str
    source_version: str
    prompt_version: str
    model: str
    generated_at: datetime
    session_date: date | None = None
    result: SessionInsightsDraftResult
