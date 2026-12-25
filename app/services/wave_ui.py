"""Typed choices and receipts for the Wave chat. Nothing here plans, saves or reads model text."""

from collections.abc import Sequence
from datetime import date

from app.schemas.actions import MoodAction, MoodEntry, TodoAction, TodoOutcome
from app.schemas.activity_attempts import ActivityAttempt
from app.schemas.practice_attempts import PracticeAttempt
from app.schemas.wave import (
    WaveActionKind,
    WaveChoice,
    WaveChoiceRef,
    WaveDecision,
    WaveOffer,
    WaveReceipt,
)


def sentence(name: str) -> str:
    """An activity is saved in the patient's words, often without a capital."""
    return name[:1].upper() + name[1:]


def mood_consent_offer() -> WaveOffer:
    return WaveOffer(
        kind="mood_consent",
        choices=[
            WaveChoice(id="log_mood", label="Log mood", role="accept"),
            WaveChoice(id="not_now", label="Not now", role="decline"),
        ],
    )


def mood_details_offer() -> WaveOffer:
    return WaveOffer(
        kind="mood_details", choices=[WaveChoice(id="save_as_is", label="Skip and save")]
    )


def report_details_offer() -> WaveOffer:
    return WaveOffer(
        kind="report_details", choices=[WaveChoice(id="just_log", label="Just log it")]
    )


def outcome_offer(kind: WaveActionKind) -> WaveOffer:
    return WaveOffer(
        kind="outcome",
        choices=[
            WaveChoice(id="completed", label="Finished"),
            WaveChoice(id="partly_completed", label="Did part of it"),
            WaveChoice(id="skipped", label="Left it undone" if kind == "todo" else "Skipped it"),
        ],
    )


def with_practice_start(offer: WaveOffer, action_id) -> WaveOffer:
    """Someone who asked for the practice may want to do it now, in the guided screen."""
    start = WaveChoice(
        id="practice_now",
        label="Practice now",
        role="accept",
        kind="practice",
        destination="practice",
        action_id=action_id,
    )
    return offer.model_copy(update={"choices": [start, *offer.choices]})


def action_offer(candidates: Sequence[tuple[object, WaveActionKind, str, str]]) -> WaveOffer | None:
    """One choice per real candidate: (id, kind, name, spoken kind)."""
    if len(candidates) < 2:
        return None
    names = [name.casefold() for _, _, name, _ in candidates]
    return WaveOffer(
        kind="action",
        choices=[
            WaveChoice(
                id=str(action_id),
                # The same name can be a To-do and an activity. Say which one.
                label=f"{sentence(name)} ({spoken})"
                if names.count(name.casefold()) > 1
                else sentence(name),
                kind=kind,
                action_id=action_id,
            )
            for action_id, kind, name, spoken in candidates
        ],
    )


def find_choice(offer: WaveOffer | None, ref: WaveChoiceRef) -> WaveChoice | None:
    """Accept a tap only for the question that is open now."""
    if offer is None or offer.id != ref.offer_id:
        return None
    return next(
        (item for item in offer.choices if item.id == ref.choice_id and not item.destination),
        None,
    )


def choice_decision(offer: WaveOffer, choice: WaveChoice) -> WaveDecision | None:
    """What an explicit tap means. An action still needs the planner to read the request."""
    match offer.kind:
        case "mood_consent":
            consent = "yes" if choice.id == "log_mood" else "no"
            return WaveDecision(choice="continue_wave_mood", mood_consent=consent)
        case "mood_details":
            return WaveDecision(choice="continue_wave_mood", skip_details=True)
        case "outcome":
            return WaveDecision(choice="continue_wave_report", outcome=choice.id)
        case "report_details":
            return WaveDecision(choice="continue_wave_report", skip_details=True)
    return None


def attempt_receipt(saved: ActivityAttempt | PracticeAttempt, title: str) -> WaveReceipt:
    return WaveReceipt(
        kind="activity" if isinstance(saved, ActivityAttempt) else "practice",
        action_id=saved.action_id,
        entry_id=saved.id,
        title=sentence(title),
        day=saved.relevant_date,
        outcome=saved.outcome,
        actual_minutes=saved.actual_minutes,
    )


def todo_receipt(action: TodoAction, saved: TodoOutcome, title: str) -> WaveReceipt:
    return WaveReceipt(
        kind="todo",
        action_id=action.id,
        entry_id=saved.id,
        title=sentence(title),
        day=saved.relevant_date,
        occurrence_date=saved.occurrence_date,
        outcome=saved.outcome,
    )


def mood_receipt(action: MoodAction, saved: MoodEntry, title: str) -> WaveReceipt:
    return WaveReceipt(
        kind="mood",
        action_id=action.id,
        entry_id=saved.id,
        title=sentence(title),
        day=saved.values.relevant_date,
        mood_value=saved.values.mood_value,
        mood_label=saved.values.mood_label,
    )


def reminder_receipt(action_id, title: str, time: str, day: date | None = None) -> WaveReceipt:
    return WaveReceipt(
        kind="reminder", action_id=action_id, title=sentence(title), time=time, day=day
    )
