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
from app.services.wave_ui import attempt_receipt, outcome_offer, report_details_offer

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


def collect_report(
    action: ActivityAction | PracticeAction,
    pending: PendingWaveReport,
    decision: WaveDecision,
) -> tuple[PendingWaveReport, WaveReply | None]:
    activity = isinstance(action, ActivityAction)
    updates = report_details(action, decision.report) if decision.report else {}
    details = report_details(action, pending.details) | updates
    pending = pending.model_copy(
        update={
            "outcome": decision.outcome or pending.outcome,
            "activity": pending.activity or (decision.activity if activity else None),
            "details": WaveReportDetails(**details),
        }
    )
    offer = None
    if activity and not pending.activity:
        question = "What activity would you like to log?"
    elif not pending.outcome:
        question = "How did it go? Did you finish, do part of it, or skip it?"
        offer = outcome_offer(pending.kind)
    elif (
        decision.skip_details
        or (pending.asked_details and updates)
        or (
            activity
            and details.get("actual_minutes")
            and (details.get("feelings_after") or details.get("how_it_went"))
        )
        or not activity
        and all(key in details for key in ("tension_before", "tension_after"))
    ):
        return pending, None
    else:
        pending.asked_details = True
        if activity:
            pieces = []
            if "actual_minutes" not in details:
                pieces.append("how long you spent")
            if "feelings_after" not in details and "how_it_went" not in details:
                pieces.append("how it felt")
        else:
            pieces = []
            if "actual_minutes" not in details:
                pieces.append("how long you practiced")
            if not all(key in details for key in ("tension_before", "tension_after")):
                pieces.append("how tense you felt before and after (0–10)")
        question = f"Want to add {' or '.join(pieces)}? You can also say ‘just log it’."
        offer = report_details_offer()
    return pending, WaveReply(message=question, waiting=True, can_skip=True, offer=offer)


def collect_todo_report(
    pending: PendingWaveReport, decision: WaveDecision, message: str
) -> tuple[PendingWaveReport, WaveReply | None]:
    # The planner can select a quote from the current message. It cannot write the note.
    note = decision.report.notes if decision.report and not decision.skip_details else None
    if not note or not note.strip() or note not in message:
        note = pending.details.notes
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
    if outcome == "completed" or note or decision.skip_details:
        return pending, None
    pending.asked_details = True
    return pending, WaveReply(
        message="Want to add a note? You can also say ‘just log it’.",
        waiting=True,
        can_skip=True,
        offer=report_details_offer(),
    )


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
