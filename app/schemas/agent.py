from typing import Literal
from uuid import UUID

from pydantic import Field

from app.schemas.session_insights import StrictModel
from app.schemas.wave import WaveOperation


class ReviewTarget(StrictModel):
    recording_id: UUID
    draft_id: str = Field(min_length=1, max_length=200)
    source_version: str = Field(min_length=1, max_length=200)


class CheckInTarget(StrictModel):
    goal: Literal["record_mood"] = "record_mood"
    recording_id: UUID
    action_id: UUID
    entry_id: UUID


class BriefTarget(StrictModel):
    goal: Literal["prepare_session"] = "prepare_session"
    recording_id: UUID


class WaveTarget(StrictModel):
    goal: Literal["wave"] = "wave"


type DecisionBasis = Literal[
    "workspace_lookup",
    "new_request",
    "tool_results",
    "user_clarified",
    "resume_report",
    "target_verified",
]


type Choice = (
    WaveOperation
    | Literal[
        "resolve_wave_match",
        "summarize_wave_activity",
        "summarize_wave_practice",
        "save_wave_mood",
        "read_check_ins",
        "read_agreement",
        "open_today",
        "open_with_history",
        "ask_question",
        "suggest_note",
        "end_reflection",
        "summarize_entry",
        "assess_patterns",
        "read_progress",
        "find_topics",
        "brief_experiences",
        "brief_patterns",
        "brief_topics",
        "resolve_actions",
        "read_schedule",
        "read_review_state",
        "review_setup",
        "review_reuse",
        "review_conflict",
        "review_remaining",
        "finish",
    ]
)


class AgentDecision(StrictModel):
    choice: Choice


type Outcome = Literal[
    "no_history",
    "history_found",
    "agreement_found",
    "opening_ready",
    "rating_received",
    "reply_received",
    "rating_pending",
    "reply_pending",
    "check_in_pending",
    "note_pending",
    "question_ready",
    "note_proposed",
    "reflection_done",
    "summary_ready",
    "entry_saved",
    "note_saved",
    "no_ratings",
    "limited_ratings",
    "comparable_ratings",
    "no_progress",
    "progress_found",
    "no_topics",
    "topics_found",
    "brief_ready",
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
    "wave_actions_found",
    "wave_memory_found",
    "wave_memory_empty",
    "wave_no_match",
    "wave_message_received",
    "wave_activity_selected",
    "wave_reminder_opened",
    "wave_activity_summarized",
    "wave_activity_note_kept",
    "wave_practice_summarized",
    "wave_practice_note_kept",
    "wave_one_match",
    "wave_multiple_matches",
    "wave_report_pending",
    "wave_mood_consent_pending",
    "wave_mood_rating_pending",
    "wave_mood_details_pending",
    "wave_mood_ready",
    "wave_confirmation_pending",
    "wave_note_pending",
    "wave_left_unlogged",
    "wave_reminders_found",
    "wave_already_saved",
    "wave_saved",
    "wave_opened",
    "wave_clarification_pending",
]


class AgentEvent(StrictModel):
    id: int
    turn: int
    kind: Literal["decision", "replan", "tool_call", "observation", "input", "verification", "stop"]
    choice: Choice | None = None
    previous: Choice | None = None
    outcome: Outcome | None = None
    based_on: int | None = None
    basis: DecisionBasis | None = None
    state: Literal["running", "succeeded", "failed", "abandoned"] = "succeeded"
    count: int | None = Field(default=None, ge=0)
    tool: Literal["finish_reflection", "generate_brief", "prepare_check_in"] | None = None
    elapsed_ms: int | None = None


class AgentSnapshot(StrictModel):
    run_id: UUID
    goal: Literal["review_session", "record_mood", "prepare_session", "wave"] = "review_session"
    revision: int = 0
    status: Literal["running", "waiting_for_user", "completed", "stopped"] = "running"
    events: list[AgentEvent] = Field(default_factory=list)
