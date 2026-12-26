"""Capture guided action outcome fields in a Wave conversation."""

from uuid import uuid4

from app.schemas.actions import ActivityAction, PracticeAction
from app.schemas.activity_attempts import (
    ActivityAttempt,
    ActivityAttemptData,
    ActivitySelection,
    SaveActivityAttemptRequest,
)
from app.schemas.agent import Outcome
from app.schemas.practice_attempts import (
    PracticeAttempt,
    PracticeAttemptData,
    SavePracticeAttemptRequest,
)
from app.schemas.wave import PendingWaveReport, WaveDecision, WaveReply, WaveReportDetails
from app.services.wave_draft import (
    LOOKS_RIGHT,
    add_words,
    draft_reply,
    own_words,
    want_to_add,
)
from app.services.wave_ui import attempt_receipt, outcome_offer

OUTCOMES = {
    "completed": "Completed",
    "partly_completed": "Partly completed",
    "skipped": "Skipped",
    "stopped_early": "Stopped early",
}
TODO_OUTCOMES = OUTCOMES | {"skipped": "Not done"}
LIMITS = {"how_it_went": 2000, "feelings_after": 1000, "notes": 2000}
type ReportResult = tuple[WaveReply, Outcome, ActivityAttempt | PracticeAttempt | None]


def report_details(action, details: WaveReportDetails) -> dict:
    fields = (
        {"actual_minutes", "how_it_went", "feelings_after"}
        if isinstance(action, ActivityAction)
        else {"actual_minutes", "tension_before", "tension_after", "notes"}
    )
    values = details.model_dump(include=fields, exclude_none=True)
    if isinstance(action, ActivityAction) and "actual_minutes" in values:
        duration = values["actual_minutes"]
        if duration < 1 or not duration.is_integer():
            values.pop("actual_minutes")
        else:
            values["actual_minutes"] = int(duration)
    return values


def spoken_details(
    updates: dict,
    current: dict,
    said: list[str],
    *,
    keep_story: bool = True,
    replace: bool = False,
) -> dict:
    """Text in a report has to be the person's own words, not the planner's version of them."""
    kept = {}
    for field, value in updates.items():
        if not isinstance(value, str):
            kept[field] = value
        elif words := own_words(value, said):
            # A story grows as they tell it. How they felt afterward is one answer.
            kept[field] = add_words(
                current.get(field),
                words,
                LIMITS[field],
                replace=replace or field == "feelings_after",
            )
        elif keep_story and said and field in {"how_it_went", "notes"} and not current.get(field):
            # The planner reworded it. Keep what they wrote instead of losing what happened.
            kept[field] = said[-1].strip()
    return kept


def collect_report(
    action: ActivityAction | PracticeAction,
    pending: PendingWaveReport,
    decision: WaveDecision,
    said: list[str],
    name: str,
    *,
    confirmed: bool = False,
    editing: bool = False,
) -> tuple[PendingWaveReport, WaveReply | None]:
    activity = isinstance(action, ActivityAction)
    current = report_details(action, pending.details)
    updates = report_details(action, decision.report) if decision.report else {}
    details = current | spoken_details(updates, current, said, replace=editing)
    details = {key: value for key, value in details.items() if key not in decision.remove}
    pending = pending.model_copy(
        update={
            "outcome": decision.outcome or pending.outcome,
            "activity": pending.activity or (decision.activity if activity else None),
            "details": WaveReportDetails(**details),
        }
    )
    if activity and not pending.activity:
        return pending, WaveReply(
            message="What activity would you like to log?", waiting=True, can_skip=True
        )
    if not pending.outcome:
        return pending, WaveReply(
            message="Did you finish, do part of it, or skip it?",
            waiting=True,
            can_skip=True,
            offer=outcome_offer(pending.kind),
        )
    if confirmed:
        return pending, None

    pieces = []
    if not pending.asked_details and not decision.skip_details and pending.outcome != "skipped":
        if activity and not (details.get("feelings_after") or details.get("how_it_went")):
            pieces = [] if "actual_minutes" in details else ["how long you spent"]
            pieces.append("how it felt")
        elif not activity and not all(
            key in details for key in ("tension_before", "tension_after")
        ):
            pieces = [] if "actual_minutes" in details else ["how long you practiced"]
            pieces.append("how tense you felt before and after (0–10)")
    pending.asked_details = True
    return pending, report_draft(pending, pending.activity or name, pieces)


def report_draft(pending: PendingWaveReport, name: str, pieces: list[str]) -> WaveReply:
    details = pending.details
    minutes = details.actual_minutes
    outcomes = TODO_OUTCOMES if pending.kind == "todo" else OUTCOMES
    return draft_reply(
        pending.kind,
        name,
        pending.day,
        [
            ("Outcome", outcomes[pending.outcome]),
            ("Time", None if minutes is None else f"{minutes:g} min"),
            ("How it went", details.how_it_went),
            ("How you felt after", details.feelings_after),
            ("Tension before", rated(details.tension_before)),
            ("Tension after", rated(details.tension_after)),
            ("Note", details.notes),
        ],
        want_to_add(pieces) if pieces else LOOKS_RIGHT,
    )


def rated(value: int | None) -> str | None:
    return None if value is None else f"{value}/10"


def collect_todo_report(
    pending: PendingWaveReport,
    decision: WaveDecision,
    said: list[str],
    name: str,
    *,
    confirmed: bool = False,
    editing: bool = False,
) -> tuple[PendingWaveReport, WaveReply | None]:
    current = pending.details.model_dump(include={"notes"}, exclude_none=True)
    updates = (
        decision.report.model_dump(include={"notes"}, exclude_none=True) if decision.report else {}
    )
    # Later replies are often about the draft itself, so only the first report keeps its whole text.
    details = current | spoken_details(
        updates, current, said, keep_story=not pending.asked_details, replace=editing
    )
    note = None if "notes" in decision.remove else details.get("notes")
    outcome = decision.outcome or pending.outcome
    pending = pending.model_copy(
        update={"outcome": outcome, "details": WaveReportDetails(notes=note)}
    )
    if outcome is None or outcome == "stopped_early":
        return pending, WaveReply(
            message="Did you finish the to-do, do part of it, or leave it undone?",
            waiting=True,
            can_skip=True,
            offer=outcome_offer("todo"),
        )
    if confirmed:
        return pending, None
    ask = not (note or pending.asked_details or decision.skip_details)
    pending.asked_details = True
    return pending, report_draft(pending, name, ["a note"] if ask else [])


def save_report(action, service, pending, attempt_day, name: str) -> ReportResult:
    selection = None
    if isinstance(action, ActivityAction):
        agreed = action.settings.agreed_activity
        selection = ActivitySelection(
            origin="agreed" if agreed else "own_idea",
            label=agreed or pending.activity,
            source_ids=action.source_ids if agreed else [],
        )
    with service._lock:
        attempts = [
            item for item in service.list_attempts(action.id) if attempt_day(item) == pending.day
        ]
        if selection:
            attempts = [
                item
                for item in attempts
                if item.selection.label.casefold() == selection.label.casefold()
            ]
        if any(item.status == "confirmed" for item in attempts):
            return (
                WaveReply(message=f"{name} is already logged for that day."),
                "wave_already_saved",
                None,
            )
        if len(attempts) > 1:
            return (
                WaveReply(
                    message="There are two drafts for that day. I’ll leave them as they are."
                ),
                "wave_left_unlogged",
                None,
            )
        draft = attempts[0] if attempts else None
        model = SaveActivityAttemptRequest if selection else SavePracticeAttemptRequest
        fields = ActivityAttemptData if selection else PracticeAttemptData
        values = draft.model_dump(include=set(fields.model_fields)) if draft else {}
        if selection and not draft:
            values["selection"] = selection
        values.update(report_details(action, pending.details))
        values.update(status="confirmed", outcome=pending.outcome, relevant_date=pending.day)
        request = model(
            **values,
            action_revision=pending.action_revision,
            expected_revision=draft.revision if draft else 0,
        )
        attempt_id = draft.id if draft else uuid4()
        saved = service.save_attempt(action.id, attempt_id, request, summarize=False)
    reply = WaveReply(message=f"Logged {name}.", changed=True, receipt=attempt_receipt(saved, name))
    return reply, "wave_saved", saved
