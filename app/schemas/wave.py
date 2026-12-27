from datetime import date, datetime
from typing import Literal
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from app.schemas.mood_preparation import MoodSupport
from app.schemas.session_insights import MoodMeasurement, StrictModel

type WaveOperation = Literal[
    "read_wave_actions",
    "read_wave_reminders",
    "read_wave_memory",
    "show_wave_memory",
    "show_wave_actions",
    "complete_wave_action",
    "log_wave_mood",
    "continue_wave_mood",
    "open_wave_action",
    "update_wave_reminder",
    "open_wave_reminders",
    "open_wave_recording",
    "open_wave_review",
    "open_wave_brief",
    "clarify_wave",
    "reply_wave",
    "continue_wave_report",
    "offer_wave_note",
    "continue_wave_note",
]
# What someone wants from a message. A topic such as “my session” can come up in any of these.
type WaveIntent = Literal["question", "request", "report", "conversation", "unclear"]
type WaveCrisisKind = Literal["self_harm", "urgent_self_harm"]
type WaveCrisisAcknowledgment = Literal["heard", "pain", "hard", "still_here"]
# What a question about the plan is after. The app writes the answer from the plan itself.
type WavePlanQuestion = Literal["day", "when", "how", "why", "status"]
type WaveClarification = Literal[
    "action",
    "completed_action",
    "report_date",
    "reminder_day",
    "reminder_time",
    "reminder_schedule",
    "open_draft",
]


class WaveMessage(StrictModel):
    role: Literal["user", "assistant"]
    text: str = Field(min_length=1, max_length=1500)


class WaveTranscriptMessage(StrictModel):
    role: Literal["user", "assistant"]
    text: str
    at: datetime


class WaveChoiceRef(StrictModel):
    """The choice someone tapped. The server resolves it against the offer it stored."""

    offer_id: UUID
    choice_id: str = Field(min_length=1, max_length=80)


class WaveReminderRef(StrictModel):
    """The reminder someone opened. It only names one: the server reads what it says."""

    kind: Literal["check_in", "todo", "activity", "practice", "session"]
    reminder_id: UUID
    action_id: UUID | None = None
    local_date: date | None = None
    time_zone: str | None = Field(default=None, max_length=120)

    @model_validator(mode="after")
    def names_its_action(self) -> "WaveReminderRef":
        if (self.kind == "session") != (self.action_id is None):
            raise ValueError("Every reminder except a session belongs to an action")
        return self


class WaveTurn(StrictModel):
    message: str = Field(min_length=1, max_length=1500, pattern=r"\S")
    sequence: int | None = Field(default=None, ge=1, le=2_147_483_647)
    activity_action_id: UUID | None = None
    history: list[WaveMessage] = Field(default_factory=list, max_length=50)
    previous: str | None = Field(default=None, max_length=3000)
    time_zone: str = Field(min_length=1, max_length=120)
    previous_reply: str | None = Field(default=None, max_length=600)
    cancel: bool = False
    # Clients with the shared inline check-in can open it instead of asking for a typed score.
    guided_mood: bool = False
    choice: WaveChoiceRef | None = None
    reminder: WaveReminderRef | None = None

    @model_validator(mode="after")
    def opens_only_a_reminder(self) -> "WaveTurn":
        if self.reminder and (self.choice or self.cancel or self.activity_action_id):
            raise ValueError("Open a reminder in a turn of its own")
        return self

    @field_validator("time_zone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Choose a valid timezone") from error
        return value


class WaveReportDetails(StrictModel):
    actual_minutes: float | None = Field(default=None, ge=0, le=1440, allow_inf_nan=False)
    how_it_went: str | None = Field(default=None, min_length=1, max_length=2000)
    feelings_after: str | None = Field(default=None, min_length=1, max_length=1000)
    notes: str | None = Field(default=None, min_length=1, max_length=2000)
    # Canonical stored values: higher tension means more tense. Explicit tension reports use these.
    tension_before: int | None = Field(default=None, ge=0, le=10, strict=True)
    tension_after: int | None = Field(default=None, ge=0, le=10, strict=True)
    # The visible app scale is the opposite. These are extraction-only; the app converts once.
    relaxed_before: int | None = Field(default=None, ge=0, le=10, strict=True)
    relaxed_after: int | None = Field(default=None, ge=0, le=10, strict=True)


type ReportOutcome = Literal["completed", "partly_completed", "skipped", "stopped_early"]


class PendingWaveReport(StrictModel):
    action_id: UUID
    action_revision: int
    kind: Literal["activity", "practice", "todo"]
    day: date
    activity: str | None = None
    outcome: ReportOutcome | None = None
    asked_details: bool = False
    expected_outcome_id: UUID | None = None
    details: WaveReportDetails = Field(default_factory=WaveReportDetails)


class PendingWaveMood(StrictModel):
    action_id: UUID
    action_revision: int
    day: date
    # They want a check-in. Saving one still needs a yes to the draft.
    consented: bool = False
    value: int | None = Field(default=None, ge=0, le=10)
    energy_value: int | None = Field(default=None, ge=0, le=10)
    sleep_quality_value: int | None = Field(default=None, ge=0, le=10)
    motivation_value: int | None = Field(default=None, ge=0, le=10)
    # The measure in the last question, and the optional ones that were already asked about.
    asking: MoodMeasurement | None = None
    asked: list[MoodMeasurement] = Field(default_factory=list)
    # A corrected score that fits more than one measure, until they say which one it is for.
    correcting: int | None = Field(
        default=None, ge=0, le=10, exclude_if=lambda value: value is None
    )
    label: str | None = Field(default=None, max_length=120)
    feeling: str | None = Field(default=None, max_length=500)
    context: str | None = Field(default=None, max_length=1500)
    asked_details: bool = False


class PendingWaveNote(StrictModel):
    # Chosen before the note is saved, so a repeated yes cannot save it twice.
    note_id: UUID = Field(default_factory=uuid4)
    day: date
    consented: bool = False
    text: str | None = Field(default=None, max_length=1500)
    feeling: str | None = Field(default=None, max_length=500)
    asked_details: bool = False


type WaveDraftField = Literal[
    "energy",
    "sleep_quality",
    "motivation",
    "feeling",
    "context",
    "actual_minutes",
    "how_it_went",
    "feelings_after",
    "tension_before",
    "tension_after",
    "notes",
]


type WaveMemoryKind = Literal["note", "check_in", "session", "action", "outcome", "upcoming"]


class WaveMemorySearch(StrictModel):
    """What to look for in saved records. An empty list or date leaves that part open."""

    words: list[str] = Field(default_factory=list, max_length=8)
    kinds: list[WaveMemoryKind] = Field(default_factory=list, max_length=6)
    since: date | None = None
    until: date | None = None


class WaveRecall(StrictModel):
    """The last question about saved records, so “what else?” can look again. No record text."""

    search: WaveMemorySearch
    # What the person called it, in their words.
    words: list[str] = Field(default_factory=list)
    # The sources of the records shown so far, and of those the last answer showed.
    shown: list[str] = Field(default_factory=list)
    last: list[str] = Field(default_factory=list)


class WaveDecision(StrictModel):
    """What the planner read in a message. It has no way to say that something was confirmed."""

    # Structured output is written in order. What they want is settled before the operation.
    intent: WaveIntent | None = None
    plan_question: WavePlanQuestion | None = None
    choice: WaveOperation
    matches: list[int] = Field(default_factory=list, max_length=8)
    outcome: ReportOutcome | None = None
    mood_value: int | None = Field(default=None, ge=0, le=10, strict=True)
    energy_value: int | None = Field(default=None, ge=0, le=10, strict=True)
    sleep_quality_value: int | None = Field(default=None, ge=0, le=10, strict=True)
    motivation_value: int | None = Field(default=None, ge=0, le=10, strict=True)
    mood_label: str | None = Field(default=None, max_length=120)
    mood_feeling: str | None = Field(default=None, max_length=500)
    mood_context: str | None = Field(default=None, max_length=1500)
    mood_consent: Literal["yes", "no"] | None = None
    activity: str | None = Field(default=None, max_length=200)
    day_offset: Literal[-1, 0, 1] | None = None
    todo_date: date | None = None
    time: str | None = Field(default=None, pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    question: str | None = Field(default=None, max_length=160)
    # What plain conversation is about. The app has its own answer for each.
    reply_kind: (
        MoodSupport
        | Literal["out_of_scope", "save_status", "about_moodi", "rating_scale", "no_opinion"]
        | None
    ) = None
    # Only a reviewed acknowledgment ID, never model-written crisis guidance.
    crisis_acknowledgment: WaveCrisisAcknowledgment | None = None
    clarify_about: WaveClarification | None = None
    report: WaveReportDetails | None = None
    skip_details: bool = False
    # Details of the open draft that the person asked to leave out.
    remove: list[WaveDraftField] = Field(default_factory=list, max_length=8)
    # Excerpts of the person's own messages, for a separate note.
    note_text: str | None = Field(default=None, max_length=1500)
    note_feeling: str | None = Field(default=None, max_length=500)
    note_requested: bool = False
    memory: WaveMemorySearch | None = None

    @field_validator("crisis_acknowledgment", mode="before")
    @classmethod
    def reviewed_acknowledgment(cls, value):
        # A malformed optional tone selection must never discard the risk classification.
        return (
            value
            if isinstance(value, str) and value in {"heard", "pain", "hard", "still_here"}
            else None
        )


type WaveActionKind = Literal["mood", "activity", "practice", "todo"]
type WaveDraftKind = WaveActionKind | Literal["note"]
type WaveDestination = WaveActionKind | Literal["recording", "review", "brief", "reminders"]


class WaveChoice(StrictModel):
    id: str = Field(min_length=1, max_length=80)
    label: str = Field(min_length=1, max_length=1200)
    role: Literal["accept", "option", "decline"] = "option"
    kind: WaveActionKind | None = None
    # A destination opens the existing screen on the device. It is never sent back.
    destination: WaveDestination | None = None
    action_id: UUID | None = None


class WaveOffer(StrictModel):
    """Choices for the question in this reply. Built from saved state, never from model text."""

    id: UUID = Field(default_factory=uuid4)
    # Nothing builds mood_details or report_details now. A chat stored before this may hold one.
    kind: Literal[
        "mood_consent",
        "mood_details",
        "outcome",
        "report_details",
        "action",
        "reminder",
        "confirm",
        "note_consent",
        "open",
    ]
    choices: list[WaveChoice] = Field(min_length=1, max_length=5)


class WaveDraftLine(StrictModel):
    label: str = Field(min_length=1, max_length=60)
    value: str = Field(min_length=1, max_length=2000)


class WaveDraft(StrictModel):
    """Exactly what a yes would save, built from the open report and never from a stored record."""

    kind: WaveDraftKind
    title: str
    day: date
    lines: list[WaveDraftLine] = Field(min_length=1, max_length=8)


class WaveReceipt(StrictModel):
    """What was stored, copied from the saved record after the write succeeded."""

    kind: WaveDraftKind | Literal["reminder"]
    # Every receipt except a note is about an agreed action.
    action_id: UUID | None = None
    entry_id: UUID | None = None
    title: str
    day: date | None = None
    occurrence_date: date | None = None
    time: str | None = None
    outcome: ReportOutcome | None = None
    actual_minutes: float | None = None
    mood_value: int | None = None
    mood_label: str | None = None
    energy_value: int | None = None
    sleep_quality_value: int | None = None
    motivation_value: int | None = None


class WaveCrisisSupport(StrictModel):
    kind: WaveCrisisKind
    acknowledgment: str
    question: str | None = Field(default=None, exclude_if=lambda value: value is None)


class WaveReply(StrictModel):
    message: str
    archive_after: datetime | None = None
    waiting: bool = False
    changed: bool = False
    can_skip: bool = False
    destination: WaveDestination | None = None
    action_id: UUID | None = None
    offer: WaveOffer | None = None
    draft: WaveDraft | None = None
    # The next message is the text of their note. This is what it says so far.
    compose: str | None = None
    receipt: WaveReceipt | None = None
    # The saved records this reply shows, such as note:<id>. The stored reply keeps only these.
    sources: list[str] = Field(default_factory=list, exclude_if=lambda value: not value)
    # The text shows or draws on saved records, which can change or go. It never comes back as chat.
    recalled: bool = Field(default=False, exclude_if=lambda value: not value)
    failed: bool = False
    support: WaveCrisisSupport | None = Field(default=None, exclude_if=lambda value: value is None)
