"""Say why an opened reminder matters and offer what comes next.

The scheduler owns every reminder. This reads the current one again from the services behind
the reminder feed, so the request only has to name it. Nothing is saved and no model is called.
"""

from datetime import date, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

from starlette.datastructures import State

from app.schemas.actions import Action, ActivityAction, PracticeAction, TodoAction
from app.schemas.activity_attempts import ActivityAttempt
from app.schemas.mood_reminders import MoodReminderCard
from app.schemas.reminders import SessionReminderCard, TodoReminderCard
from app.schemas.wave import (
    PendingWaveReport,
    WaveChoice,
    WaveOffer,
    WaveReminderRef,
    WaveReply,
)
from app.services.action_schedule import occurrence_schedule
from app.services.actions import ActionNotFoundError
from app.services.activity_attempts import ActivityAttemptError
from app.services.reminder_scheduler import scheduled_instant
from app.services.wave_ui import outcome_offer, sentence

type ReminderCard = MoodReminderCard | SessionReminderCard | TodoReminderCard

CLOSED = "That reminder has passed or changed, so I haven’t logged anything."
ASK = "Let me know how it goes."
RECENT_ACTIVITY = timedelta(days=7)
PREVIOUS_OUTCOMES = {
    "completed": "you logged finishing it",
    "partly_completed": "you logged doing part of it",
    "stopped_early": "you logged stopping early",
}


class ReminderOpening(NamedTuple):
    reply: WaveReply
    # What the person can answer. It is kept with the open question and never saved here.
    report: PendingWaveReport | None = None


def open_reminder(services: State, ref: WaveReminderRef) -> ReminderOpening:
    try:
        # Read the action first. If the plan changes later, its revision no longer matches and
        # the answer is refused.
        action = services.action_service.load_action(ref.action_id) if ref.action_id else None
        card = current_card(services, ref, action)
    except ActionNotFoundError:
        card = None
    if card is None or not names(ref, card):
        return ReminderOpening(WaveReply(message=CLOSED))
    if isinstance(card, SessionReminderCard):
        choice = guided("Prepare for session", "brief")
        return ReminderOpening(only(f"{card.text} {card.context}", choice))
    if isinstance(card, MoodReminderCard):
        choice = guided("Check in", "mood", card)
        return ReminderOpening(only(card.text, choice))
    return open_action(services, action, card)


def current_card(
    services: State, ref: WaveReminderRef, action: Action | None
) -> ReminderCard | None:
    """The reminder the feed would show now, or None if it no longer applies."""
    if ref.kind == "session":
        return services.session_reminder_service.card()
    if ref.kind == "check_in":
        cards = services.mood_reminder_service.feed().reminders
        return next((card for card in cards if card.id == ref.reminder_id), None)
    if ref.kind == "todo" and isinstance(action, TodoAction):
        service = services.todo_reminder_service
    elif (ref.kind == "activity" and isinstance(action, ActivityAction)) or (
        ref.kind == "practice" and isinstance(action, PracticeAction)
    ):
        service = services.recurring_reminder_service
    else:
        return None
    return service.card(action, service.now())


def names(ref: WaveReminderRef, card: ReminderCard) -> bool:
    return card.id == ref.reminder_id and all(
        getattr(card, field, None) == getattr(ref, field)
        for field in ("action_id", "local_date", "time_zone")
    )


def activity_day(attempt: ActivityAttempt, zone: ZoneInfo) -> date:
    return attempt.relevant_date or attempt.created_at.astimezone(zone).date()


def previous_activity(
    action: ActivityAction, attempts: list[ActivityAttempt], day: date, zone: ZoneInfo
) -> str:
    schedule = action.schedule
    if not schedule or not schedule.repeat or not action.settings.agreed_activity:
        return ASK
    occurrences = occurrence_schedule(schedule, "00:00")
    if not occurrences or occurrences.zone != zone or not occurrences.includes(day):
        return ASK
    recent = [
        (on, item)
        for item in attempts
        if item.status == "confirmed"
        and timedelta(0) < day - (on := activity_day(item, zone)) <= RECENT_ACTIVITY
    ]
    if not recent:
        return ASK
    last_day = max(on for on, _ in recent)
    last = [item for on, item in recent if on == last_day]
    if len(last) != 1 or not occurrences.includes(last_day):
        return ASK
    attempt = last[0]
    if (
        attempt.action_revision != action.revision
        or attempt.selection.origin != "agreed"
        or attempt.selection.label != action.settings.agreed_activity.strip()
        or attempt.selection.source_ids != action.source_ids
    ):
        return ASK
    outcome = PREVIOUS_OUTCOMES.get(attempt.outcome or "")
    return f"Last time, {outcome}. Want to log how it went today?" if outcome else ASK


def open_action(
    services: State, action: TodoAction | ActivityAction | PracticeAction, card: TodoReminderCard
) -> ReminderOpening:
    message = f"{sentence(card.text)}\n{card.context}"
    service, latest, activity = services.recurring_reminder_service, None, None
    if isinstance(action, TodoAction):
        kind, screen = "todo", guided("Open to-do", "todo", card)
        service = services.todo_reminder_service
        latest = services.action_service.latest_todo_outcome(action, card.local_date)
    elif isinstance(action, ActivityAction):
        kind, screen = "activity", guided("Open activity", "activity", card)
        activity = action.settings.agreed_activity
    else:
        kind, screen = "practice", guided("Practice now", "practice", card)

    zone = (
        ZoneInfo(card.time_zone)
        if card.time_zone
        else services.action_service.todo_outcome_zone(action, "UTC")
    )
    now = service.now()
    today = now.astimezone(zone).date()
    schedule = action.schedule
    planned = card.local_date or (schedule.date if schedule else None)
    if not planned and isinstance(action, TodoAction):
        planned = action.settings.due_date
    if planned and planned > today:
        return ReminderOpening(only(message, screen))
    if schedule and schedule.time and planned == today:
        starts_at = scheduled_instant(planned, schedule.time, ZoneInfo(schedule.time_zone))
        if starts_at is None or starts_at > now:
            return ReminderOpening(only(message, screen))

    ask = ASK
    if isinstance(action, ActivityAction):
        try:
            attempts = services.activity_attempt_service.list_attempts(action.id)
        except ActivityAttemptError:
            # History is optional. The current reminder already passed its own checks.
            attempts = []
        day = card.local_date or today
        current = [item for item in attempts if activity_day(item, zone) == day]
        if any(item.status == "confirmed" for item in current):
            return ReminderOpening(WaveReply(message=CLOSED))
        if current:
            if len(current) != 1 or current[0].action_revision != action.revision:
                return ReminderOpening(only(message, screen))
            return ReminderOpening(
                only(
                    f"{message}\nYou have an unfinished check-in for this activity.",
                    guided("Resume activity", "activity", card),
                )
            )
        if day == today:
            ask = previous_activity(action, attempts, day, zone)

    if kind == "activity" and not activity:
        # The person picks the activity in the guided screen, or names it in the chat.
        offer = only(message, screen).offer
    else:
        offer = outcome_offer(kind)
        later = screen.model_copy(update={"role": "option"})
        choices = [screen, *offer.choices] if kind == "practice" else [*offer.choices, later]
        offer = offer.model_copy(update={"choices": choices})
    return ReminderOpening(
        WaveReply(
            message=f"{message}\n{ask}" if ask != ASK else f"{message} {ask}",
            waiting=True,
            offer=offer,
        ),
        PendingWaveReport(
            action_id=action.id,
            action_revision=action.revision,
            kind=kind,
            day=card.local_date or today,
            activity=activity,
            expected_outcome_id=latest.id if latest else None,
        ),
    )


def guided(
    label: str, destination: str, card: MoodReminderCard | TodoReminderCard | None = None
) -> WaveChoice:
    """Open the existing screen for this reminder. The device does that, so nothing is sent."""
    return WaveChoice(
        id="open_reminder",
        label=label,
        role="accept",
        kind=destination if card else None,
        destination=destination,
        action_id=card.action_id if card else None,
    )


def only(message: str, choice: WaveChoice) -> WaveReply:
    return WaveReply(message=message, offer=WaveOffer(kind="reminder", choices=[choice]))
