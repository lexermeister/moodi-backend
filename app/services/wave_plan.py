"""Answer questions about the plan: what is on for a day, when something is and what was agreed.

Every word here comes from the approved plan and its confirmed entries. The planner only says which
actions and which day a question is about, so it cannot swap two times or add a step.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.schemas.actions import Action, ActivityAction, MoodAction, PracticeAction, TodoAction
from app.schemas.wave import WaveChoice, WaveOffer
from app.services.action_schedule import occurrence_schedule, repeat_label
from app.services.mood_schedule import schedule_dates
from app.services.reminder_scheduler import ReminderSchedule, cadence_weekdays
from app.services.wave_response import REPORT_OUTCOMES, clock_label, listed, quoted
from app.services.wave_ui import label, sentence

COUNTS = ("one thing", "two things", "three things", "four things", "five things")
MOST_LATER = 3
MOST_BUTTONS = 3
# The same daily wording that Home reads when an action has no saved schedule.
EVERY_DAY = re.compile(r"\s*(?:daily|every day|once (?:a|per|each) day)\s*", re.IGNORECASE)
BUTTONS = {
    "record_mood": ("Check in now", "mood"),
    "practise_relaxation_breathing": ("Practice now", "practice"),
    "do_enjoyable_or_meaningful_activity": ("Open activity", "activity"),
    "todo": ("Open to-do", "todo"),
}


@dataclass(frozen=True)
class PlanItem:
    action: Action
    name: str
    # Today where this action is planned, which can differ from today where the person is.
    today: date
    dates: ReminderSchedule | None
    time: str | None
    # What was logged for today, such as “completed”.
    logged: str | None = None
    # Finished for good. A to-do that repeats only closes the days in `finished`.
    done: bool = False
    finished: frozenset[date] = frozenset()
    session_day: date | None = None

    @property
    def one_off(self) -> bool:
        return isinstance(self.action, TodoAction) and not (
            self.action.schedule and self.action.schedule.repeat
        )

    @property
    def minutes(self) -> str | None:
        amount = getattr(self.action.settings, "duration_minutes", None)
        return f"for {amount:g} minute{'' if amount == 1 else 's'}" if amount else None

    def on(self, day: date) -> bool:
        return self.dates is not None and self.dates.includes(day)

    def next(self, after: date) -> date | None:
        return next_day(self.dates, after + timedelta(days=1), self.finished)

    @property
    def open_today(self) -> bool:
        return self.on(self.today) and not (self.logged or self.done)

    @property
    def overdue(self) -> date | None:
        due = self.dates.start if self.one_off and self.dates and not self.done else None
        return due if due and due < self.today else None

    def told(self, day: str | None = None) -> str:
        """Its name with the time and length that were agreed."""
        at = f"at {clock_label(self.time)}" if self.time else None
        return " ".join(filter(None, [self.name, day, at, self.minutes]))

    def later(self, day: date) -> str:
        # A day without a time is a deadline. With one, it is when they plan to do it.
        before = "by" if self.one_off and not self.time else "on"
        return on_day(day, self.today, before)


def day_text(day: date, today: date) -> str:
    """Today, tomorrow, yesterday, or the weekday and date."""
    near = {0: "today", 1: "tomorrow", -1: "yesterday"}.get((day - today).days)
    if near:
        return near
    return f"{day:%A}, {day:%B} {day.day}" + (f", {day.year}" if day.year != today.year else "")


def on_day(day: date, today: date, before: str = "on") -> str:
    text = day_text(day, today)
    return text if before == "on" and "," not in text else f"{before} {text}"


def planned_dates(action: Action, zone: ZoneInfo) -> ReminderSchedule | None:
    """The days an action is planned for, by the rules Home uses. None when no day was agreed."""
    if schedule := action.schedule:
        return occurrence_schedule(schedule, schedule.time or "00:00")
    if isinstance(action, TodoAction):
        due = action.settings.due_date
        return ReminderSchedule(None, None, "00:00", zone, due, due) if due else None
    settings = action.settings
    if isinstance(action, MoodAction):
        first, last = schedule_dates(action)
        if settings.cadence:
            weekdays = cadence_weekdays(settings.cadence, settings.weekly_weekday)
            return ReminderSchedule(weekdays, None, "00:00", zone, first, last)
        if EVERY_DAY.fullmatch(settings.frequency):
            return ReminderSchedule(None, None, "00:00", zone, first, last)
        return None
    if EVERY_DAY.fullmatch(settings.frequency or ""):
        return ReminderSchedule(None, None, "00:00", zone, None, None)
    return None


def finished_days(action: Action) -> frozenset[date]:
    """The days of a repeating to-do that are done. Its other days stay planned, as on Home."""
    if not isinstance(action, TodoAction) or not (action.schedule and action.schedule.repeat):
        return frozenset()
    return frozenset(entry.local_date for entry in action.occurrence_completions)


def next_day(dates: ReminderSchedule | None, start: date, finished: frozenset[date]) -> date | None:
    """The first planned day from `start` that is not done yet."""
    days = dates.dates_from(start) if dates else ()
    return next((day for day in days if day not in finished), None)


def plan_time(action: Action) -> str | None:
    if action.schedule:
        return action.schedule.time
    return action.settings.preferred_check_in_time if isinstance(action, MoodAction) else None


def plan_zone(action: Action, fallback: ZoneInfo) -> ZoneInfo:
    if action.schedule:
        return ZoneInfo(action.schedule.time_zone)
    named = isinstance(action, MoodAction) and action.settings.preferred_time_zone
    return ZoneInfo(named) if named else fallback


def names(actions: Sequence[Action]) -> list[str]:
    """What to call each action in a sentence, the way Home and the suggestions do."""

    def short(action: Action) -> str:
        if isinstance(action, MoodAction):
            return "your mood check-in"
        if isinstance(action, PracticeAction):
            said = f"{action.settings.exact_task} {action.settings.technique or ''}"
            return f"your {'breathing' if 'breath' in said.casefold() else 'relaxation'} practice"
        return quoted(label(action))

    found = [short(action) for action in actions]
    return [
        f"{name} {quoted(label(action))}"
        if found.count(name) > 1 and isinstance(action, PracticeAction)
        else name
        for name, action in zip(found, actions, strict=True)
    ]


def plan_items(
    actions: Sequence[Action],
    recent: Sequence[dict],
    now: datetime,
    zone: ZoneInfo,
    session_days: Sequence[date | None],
) -> list[PlanItem]:
    """The plan as it stands. `recent` holds each action's latest entries, as they were read."""
    items = []
    for action, name, read, session_day in zip(
        actions, names(actions), recent, session_days, strict=True
    ):
        place = plan_zone(action, zone)
        today = now.astimezone(place).date()
        finished = finished_days(action)
        if isinstance(action, TodoAction):
            logged = "completed" if today in finished else None
        else:
            logged = next(
                (
                    entry.get("outcome") or "completed"
                    for entry in read["recent"]
                    if entry["status"] == "confirmed" and entry["date"] == today.isoformat()
                ),
                None,
            )
        items.append(
            PlanItem(
                action=action,
                name=name,
                today=today,
                dates=planned_dates(action, place),
                time=plan_time(action),
                logged=logged,
                done=isinstance(action, TodoAction) and action.completed_at is not None,
                finished=finished,
                session_day=session_day,
            )
        )
    return items


def _from_session(items: Sequence[PlanItem]) -> str:
    """Where these were agreed, when that is one session."""
    days = {(item.session_day, item.today) for item in items}
    if len(days) != 1 or not (found := days.pop())[0]:
        return ""
    text = day_text(*found)
    return f"From your session on {text}, " if "," in text else f"From {text}’s session, "


def _have(items: Sequence[PlanItem], day: str, *, past: bool = False) -> str:
    shown = listed([item.told() for item in items[: len(COUNTS)]])
    count = COUNTS[len(items) - 1] if len(items) <= len(COUNTS) else f"{len(items)} things"
    rest = len(items) - len(COUNTS)
    more = f", and {rest} more" if rest > 0 else ""
    have = f"you {'had' if past else 'have'} {count} for {day}: {shown}{more}."
    return sentence(f"{_from_session(items)}{have}")


def day_answer(items: Sequence[PlanItem], day: date | None = None) -> str:
    """What the plan has for one day. Without a day it is today, with what is open or comes next."""
    if not items:
        return "Nothing in your plan is active right now."
    if day is not None:
        # Tomorrow's can be finished already, after an early reminder. A past day was still planned.
        planned = in_order(
            [
                item
                for item in items
                if item.on(day)
                and not item.done
                and not (day >= item.today and day in item.finished)
            ]
        )
        text = day_text(day, items[0].today)
        if planned:
            return _have(planned, text, past=day < items[0].today)
        return f"Nothing in your plan is set for {text}."
    due = in_order([item for item in items if item.open_today])
    closed = in_order(
        [item for item in items if item.logged or (item.done and item.on(item.today))]
    )
    if due:
        parts = [_have(due, "today")]
    else:
        parts = [f"Nothing {'else ' if closed else ''}is set for today."]
    if closed:
        parts.append(f"You’ve already logged {listed([_closed(item) for item in closed])}.")
    parts += [
        f"{sentence(item.name)} was due {on_day(late, item.today)} and is still open."
        for item in items
        if (late := item.overdue)
    ]
    waiting = [item for item in items if not (item in due or item in closed or item.done)]
    later = sorted(
        (
            (found, item.time or "24:00", at)
            for at, item in enumerate(waiting)
            if (found := item.next(item.today))
        ),
    )
    if later:
        shown = [waiting[at].told(waiting[at].later(found)) for found, _, at in later]
        parts.append(f"Later: {listed(shown[:MOST_LATER])}.")
    if unset := [item.name for item in waiting if item.dates is None]:
        parts.append(f"With no set day: {listed(unset[:MOST_LATER])}.")
    return " ".join(parts)


def in_order(items: Sequence[PlanItem]) -> list[PlanItem]:
    return sorted(items, key=lambda item: item.time or "24:00")


def _closed(item: PlanItem) -> str:
    partial = item.logged and item.logged != "completed"
    return f"{item.name} ({REPORT_OUTCOMES[item.logged]})" if partial else item.name


def when_answer(item: PlanItem) -> str:
    name, at = sentence(item.name), f" at {clock_label(item.time)}" if item.time else ""
    if item.done:
        return f"{name} is done."
    if late := item.overdue:
        return f"{name} was due {on_day(late, item.today)} and is still open."
    following = item.next(item.today)
    if item.logged:
        text = f"You’ve already logged {item.name} today."
        return f"{text} Next is {day_text(following, item.today)}{at}." if following else text
    day = item.today if item.on(item.today) else following
    if day is None:
        return f"{name} has no set day{at}."
    verb = "is due" if item.one_off and not item.time else "is set for"
    text = (
        f"{name} {verb} {item.later(day) if verb == 'is due' else day_text(day, item.today)}{at}."
    )
    schedule = item.action.schedule
    if schedule and schedule.repeat and (often := repeat_label(schedule)):
        text += f" It repeats {_often(schedule.repeat, often)}."
    return text


def _often(repeat: str, text: str) -> str:
    on = repeat == "weekdays" or (repeat == "weekly" and not text.startswith("Weekly"))
    text = text if repeat == "weekly" and on else text[:1].lower() + text[1:]
    return f"on {text}" if on else text


def how_answer(item: PlanItem) -> str:
    """What was agreed, in the words they approved. Later lines hold their private notes."""
    settings = item.action.settings
    task = settings.exact_task.strip().splitlines()[0].rstrip(".")
    text = f"What you agreed for {item.name}: “{task}”"
    if item.minutes:
        text += f", {item.minutes}"
    limits = isinstance(item.action, PracticeAction) and (settings.limits or "").strip()
    return f"{text}." + (f" And: “{limits.rstrip('.')}”." if limits else "")


def open_offer(items: Sequence[PlanItem]) -> WaveOffer | None:
    """Buttons for what can be done now. Each opens the same check-in that Home does."""
    ready = [item for item in in_order(items) if item.open_today or item.overdue][:MOST_BUTTONS]
    kinds = [item.action.type for item in ready]
    choices = []
    for item in ready:
        text, destination = BUTTONS[item.action.type]
        if kinds.count(item.action.type) > 1 and isinstance(
            item.action, (ActivityAction, PracticeAction, TodoAction)
        ):
            text = sentence(label(item.action))
        choices.append(
            WaveChoice(
                id=f"open_{item.action.id}",
                label=text,
                kind=destination,
                destination=destination,
                action_id=item.action.id,
            )
        )
    return WaveOffer(kind="open", choices=choices) if choices else None
