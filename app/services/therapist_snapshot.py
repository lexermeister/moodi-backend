import json
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID

from starlette.datastructures import State

from app.schemas.action_schedule import ActionSchedule
from app.schemas.actions import Action, ActivityAction, MoodAction, PracticeAction, TodoAction
from app.schemas.session_insights import (
    ActionCandidate,
    EnjoyableActivityCandidate,
    PracticeCandidate,
    RecordMoodCandidate,
    StrictModel,
    TodoCandidate,
)
from app.services.actions import ActionConflictError, ActionNotFoundError
from app.services.recording_storage import DEMO_SESSION_SUFFIX, RecordingNotFoundError
from app.services.session_insights_review import (
    InsightsReviewConflictError,
    InsightsReviewDraftNotFoundError,
    InsightsReviewNotFoundError,
)
from app.services.transcript_store import TranscriptStore


class FictionalSessionRequired(Exception):
    pass


class ShareBlocked(Exception):
    def __init__(self, reason: Literal["summary", "actions", "private_text"]):
        self.reason = reason


class SharedSection(StrictModel):
    heading: str
    points: list[str]


class SharedAction(StrictModel):
    title: str
    instructions: str
    details: dict[str, str]


class ReviewSnapshot(StrictModel):
    coverage_note: str | None
    summary: list[SharedSection]
    actions: list[SharedAction]


@dataclass(frozen=True)
class BoundSnapshot:
    content: ReviewSnapshot
    version: str
    draft_id: str
    summary_revision: int


MEASUREMENTS = {
    "mood": "Mood",
    "energy": "Energy",
    "sleep_quality": "Sleep quality",
    "motivation": "Motivation",
}
WEEKDAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def require_fictional_session(services: State, recording_id: UUID) -> None:
    try:
        recording = services.recording_storage.find(recording_id, include_demo=True)
    except RecordingNotFoundError as error:
        raise FictionalSessionRequired from error
    if recording.suffix != DEMO_SESSION_SUFFIX:
        raise FictionalSessionRequired
    transcript = TranscriptStore(services.directory).load(recording_id)
    if transcript is None or transcript.model != "fictional-transcript":
        raise FictionalSessionRequired


def load_snapshot(services: State, recording_id: UUID) -> BoundSnapshot:
    require_fictional_session(services, recording_id)
    try:
        review = services.session_insights_review_service.load(recording_id)
    except (
        InsightsReviewConflictError,
        InsightsReviewDraftNotFoundError,
        InsightsReviewNotFoundError,
    ) as error:
        raise ShareBlocked("summary") from error

    draft = services.session_insights_service.load_completed(recording_id)
    if draft is None:
        raise ShareBlocked("summary")
    generated_points = {
        bullet.text for section in draft.result.sections for bullet in section.bullets
    }
    summary = []
    for section in review.sections:
        points = [
            item.displayed_text
            for item in section.items
            if item.disposition != "removed" and item.displayed_text
        ]
        if any(point not in generated_points for point in points):
            raise ShareBlocked("private_text")
        if points:
            summary.append(SharedSection(heading=section.heading, points=points))

    try:
        confirmation, plan = services.action_service.load_confirmed_plan(recording_id)
    except (ActionNotFoundError, ActionConflictError) as error:
        raise ShareBlocked("actions") from error
    if (review.draft_id, review.source_version) != (
        confirmation.draft_id,
        confirmation.source_version,
    ):
        raise ShareBlocked("actions")
    content = ReviewSnapshot(
        coverage_note=draft.result.coverage_note,
        summary=summary,
        actions=[_shared_action(candidate, action) for candidate, action in plan],
    )
    binding = json.dumps(
        {
            "summary_revision": review.revision,
            "confirmation": confirmation.model_dump(mode="json"),
            "action_revisions": [
                # Completion increments Todo.revision once without changing the plan.
                action.revision
                - int(isinstance(action, TodoAction) and action.completed_at is not None)
                for _, action in plan
            ],
            "content": content.model_dump(),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return BoundSnapshot(
        content=content,
        version=sha256(binding.encode()).hexdigest(),
        draft_id=review.draft_id,
        summary_revision=review.revision,
    )


def _shared_action(candidate: ActionCandidate, action: Action) -> SharedAction:
    if isinstance(action, MoodAction) and isinstance(candidate, RecordMoodCandidate):
        settings = action.settings
        _require_original(
            settings, candidate, "exact_task", "frequency", "timing", "reference_period"
        )
        if settings.configuration != candidate.configuration:
            raise ShareBlocked("private_text")
        details = {
            "Record": ", ".join(MEASUREMENTS[item] for item in settings.what_to_record),
            "Reference period": settings.reference_period,
        }
        if settings.configuration.scale:
            scale = settings.configuration.scale
            details["Scale"] = f"0 ({scale.minimum_label}) to 10 ({scale.maximum_label})"
        if action.schedule:
            details.update(
                _schedule_details(action.schedule, candidate if candidate.source_ids else None)
            )
            if action.schedule.date is None:
                details["Schedule"] = "Record when you want to"
            return _action("Record mood", settings.exact_task, details)
        if settings.duration_kind == "unscheduled":
            details["Schedule"] = "Record when you want to"
        elif settings.preferred_check_in_time:
            cadence = {"daily": "Daily", "weekdays": "Weekdays", "weekly": "Weekly"}.get(
                settings.cadence, settings.frequency
            )
            if settings.weekly_weekday is not None:
                cadence = f"{cadence} on {WEEKDAYS[settings.weekly_weekday]}"
            details["Schedule"] = (
                f"{cadence} at {settings.preferred_check_in_time} ({settings.preferred_time_zone})"
            )
        else:
            details["Frequency"] = settings.frequency
            details["When"] = settings.timing
        details["Starts"] = settings.start_date
        details["Ends"] = settings.end_date
        if settings.duration_kind == "ongoing":
            details["Duration"] = "Ongoing"
        return _action("Record mood", settings.exact_task, details)

    if isinstance(action, ActivityAction) and isinstance(candidate, EnjoyableActivityCandidate):
        settings = action.settings
        _require_original(
            settings,
            candidate,
            "exact_task",
            "agreed_activity",
            "frequency",
            "timing",
            "reference_period",
        )
        return _action(
            settings.agreed_activity or "Do an enjoyable activity",
            settings.exact_task,
            {
                **(
                    _schedule_details(action.schedule, candidate)
                    if action.schedule
                    else {
                        "Frequency": settings.frequency,
                        "When": settings.timing,
                    }
                ),
                "Reference period": settings.reference_period,
                "Reminder": (
                    f"{settings.reminder_time} ({settings.reminder_time_zone})"
                    if settings.reminder_time
                    else None
                ),
            },
        )

    if isinstance(action, PracticeAction) and isinstance(candidate, PracticeCandidate):
        settings = action.settings
        _require_original(
            settings,
            candidate,
            "exact_task",
            "technique",
            "resource_url",
            "duration_minutes",
            "repetitions",
            "limits",
            "timing",
        )
        if settings.frequency != (candidate.frequency or "Every day"):
            raise ShareBlocked("private_text")
        return _action(
            "Practice breathing"
            if "breath" in f"{settings.exact_task} {settings.technique}".lower()
            else "Practice relaxation",
            settings.exact_task,
            {
                "Technique": settings.technique,
                "Duration": f"{settings.duration_minutes:g} min"
                if settings.duration_minutes
                else None,
                "Repetitions": settings.repetitions,
                "Limits": settings.limits,
                **(
                    _schedule_details(action.schedule, candidate)
                    if action.schedule
                    else {
                        "Frequency": settings.frequency,
                        "When": settings.timing,
                    }
                ),
                "Resource": settings.resource_url,
            },
        )

    if isinstance(action, TodoAction) and isinstance(candidate, TodoCandidate):
        _require_original(action.settings, candidate, "exact_task")
        if action.title != candidate.title or action.agreed_timing != candidate.timing:
            raise ShareBlocked("private_text")
        return _action(
            action.title or "To-do",
            action.settings.exact_task,
            _schedule_details(action.schedule, candidate)
            if action.schedule
            else {"Agreed timing": action.agreed_timing, "Due date": action.settings.due_date},
        )

    raise ShareBlocked("actions")


def _schedule_details(
    schedule: ActionSchedule,
    candidate: EnjoyableActivityCandidate
    | PracticeCandidate
    | RecordMoodCandidate
    | TodoCandidate
    | None,
) -> dict:
    frequencies = {"daily": "Daily", "weekdays": "Weekdays", "weekly": "Weekly"}
    frequency = frequencies.get(schedule.repeat)
    if schedule.repeat == "weekly" and schedule.date:
        frequency = f"Weekly on {WEEKDAYS[schedule.date.weekday()]}"
    details = {
        "Starts" if schedule.repeat else "Date": schedule.date,
        "Time": f"{schedule.time} ({schedule.time_zone})" if schedule.time else None,
        "Frequency": frequency,
        "Ends": schedule.end_date,
    }
    if candidate is None:
        return details

    # The patient sees agreed wording that adds context to the editable calendar schedule.
    instructions = candidate.exact_task.casefold()
    timing = (candidate.timing or "").strip()
    timing_text = timing.casefold().rstrip(".!?")
    simple_date = schedule.date and re.fullmatch(r"\d{4}-\d{2}-\d{2}", timing_text)
    simple_time = schedule.time and re.fullmatch(
        r"(?:at )?(?:(?:1[0-2]|0?[1-9])(?::[0-5]\d)?\s*[ap]\.?m|(?:[01]\d|2[0-3]):[0-5]\d)",
        timing_text,
    )
    if timing_text and timing_text not in instructions and not (simple_date or simple_time):
        details["Agreed timing"] = timing

    agreed_frequency = (
        "" if isinstance(candidate, TodoCandidate) else (candidate.frequency or "").strip()
    )
    cadence_text = agreed_frequency.casefold().rstrip(".!?")
    one_off = re.fullmatch(r"once|one[- ]off", cadence_text)
    simple_repeat = schedule.repeat and re.fullmatch(
        r"daily|weekdays|weekly|(?:once )?(?:each|every) (?:day|weekday|week)"
        r"|once a (?:day|week)|on weekdays",
        cadence_text,
    )
    if cadence_text and cadence_text not in instructions and not (one_off or simple_repeat):
        details["Agreed frequency"] = agreed_frequency
    return details


def _require_original(settings: StrictModel, candidate: ActionCandidate, *fields: str) -> None:
    # Guest inputs can contain arbitrary text. Share only fields from this server's fictional draft.
    if any(getattr(settings, field) != getattr(candidate, field) for field in fields):
        raise ShareBlocked("private_text")


def _action(title: str, instructions: str, details: dict) -> SharedAction:
    return SharedAction(
        title=title,
        instructions=instructions,
        details={label: str(value) for label, value in details.items() if value is not None},
    )
