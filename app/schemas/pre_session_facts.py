from datetime import date
from typing import Literal

from pydantic import Field

from app.schemas.session_insights import StrictModel

type MetricKey = Literal["mood", "energy", "sleep_quality", "motivation"]
type ActionKind = Literal[
    "record_mood", "do_enjoyable_or_meaningful_activity", "practise_relaxation_breathing", "todo"
]
type Outcome = Literal["completed", "partly_completed", "stopped_early", "skipped"]


class MetricRating(StrictModel):
    day: date
    value: int = Field(ge=0, le=10)


class MetricSeries(StrictModel):
    metric: MetricKey
    # Separate whole-day scales by their stored identifiers, without exposing those IDs.
    number: int = Field(ge=1)
    ratings: list[MetricRating]
    rated_days: int = Field(ge=1)
    low: int = Field(ge=0, le=10)
    high: int = Field(ge=0, le=10)


class RecordedOutcome(StrictModel):
    day: date
    outcome: Outcome
    reported_date_only: bool = False
    note: str | None = Field(default=None, max_length=2000, exclude_if=lambda value: value is None)


class ActionOutcome(StrictModel):
    kind: ActionKind
    title: str
    schedule: Literal["recorded", "unscheduled", "unknown"]
    in_progress: bool = False
    records: list[RecordedOutcome] = Field(default_factory=list)


class IntervalFacts(StrictModel):
    time_zone: str
    eligible_days: int = Field(ge=0)
    partial_first_day: bool = False
    metrics: list[MetricSeries] = Field(default_factory=list)
    actions: list[ActionOutcome] = Field(default_factory=list)
