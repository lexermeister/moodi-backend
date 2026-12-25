from typing import Literal
from uuid import UUID

from pydantic import Field

from app.schemas.session_insights import StrictModel


class ReviewTarget(StrictModel):
    recording_id: UUID
    draft_id: str = Field(min_length=1, max_length=200)
    source_version: str = Field(min_length=1, max_length=200)


type Choice = Literal[
    "resolve_actions",
    "read_schedule",
    "read_review_state",
    "review_setup",
    "review_reuse",
    "review_conflict",
    "review_remaining",
    "finish",
]


class AgentDecision(StrictModel):
    choice: Choice


type Outcome = Literal[
    "needs_setup",
    "already_active",
    "conflict",
    "mixed",
    "scheduled",
    "unscheduled",
    "review_changed",
    "summary_pending",
    "actions_pending",
    "confirmation_pending",
    "activated",
    "linked_existing",
    "rejected",
    "confirmed",
    "superseded",
    "interrupted",
    "limit",
    "unavailable",
]


class AgentEvent(StrictModel):
    id: int
    turn: int
    kind: Literal["decision", "replan", "tool_call", "observation", "verification", "stop"]
    choice: Choice | None = None
    previous: Choice | None = None
    outcome: Outcome | None = None
    based_on: int | None = None
    state: Literal["running", "succeeded", "failed"] = "succeeded"
    elapsed_ms: int | None = None


class AgentSnapshot(StrictModel):
    run_id: UUID
    goal: Literal["review_session"] = "review_session"
    revision: int = 0
    status: Literal["running", "waiting_for_user", "completed", "stopped"] = "running"
    events: list[AgentEvent] = Field(default_factory=list)
