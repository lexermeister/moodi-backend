"""Render Wave messages from server outcomes and bounded planner reply kinds."""

import re
from datetime import date, timedelta

from app.schemas.action_schedule import ActionSchedule
from app.schemas.reminders import RecurringReminderRule, TodoReminderRule
from app.schemas.session_insights import WEEKDAYS
from app.schemas.wave import WaveClarification, WaveReceipt
from app.services.action_schedule import repeat_label
from app.services.mood_preparation import SUPPORT_MESSAGES

# Plain statements about harming oneself. The planner reads context far better than this can, so
# this only makes sure that support is never missing when the planner misses it or is unavailable.
SELF_HARM = re.compile(
    r"\b(?:kill(?:ing)? my\s*self|suicid\w*|end(?:ing)? (?:my (?:own )?life|it all)|"
    r"tak(?:e|ing) my (?:own )?life|want to die|wish i (?:was|were) dead|better off dead|"
    r"don.t want to (?:live|be alive|be here anymore)|"
    r"(?:want|wanted|wanting|going|plan\w*|think\w*|thought\w*|about|might|urges?|feel like)\b"
    r"[^.!?]{0,40}\b(?:hurt|harm|cut)\w* my\s*self)\b(?! some slack)",
    re.IGNORECASE,
)
# Only used in place of “I can't answer that”, so a wrong match costs nothing.
MEDICATION = re.compile(
    r"\b(?:medication|medicines?|meds|pills?|tablets?|dose|doses|dosage|antidepressants?|ssris?|"
    r"prescription)\b",
    re.IGNORECASE,
)
LEFT_UNLOGGED = "Of course. I’ll leave it unlogged."
# What Wave says when the plan is read and it still cannot tell what someone wants.
UNSURE = "I’m not sure how to help with that yet."
UNSURE_PICK = f"{UNSURE} If it’s about something in your plan, pick it here. Or tell me a bit more."
UNSURE_NAME = (
    f"{UNSURE} If it’s about something in your plan, tell me which one. Or tell me a bit more."
)
UNSURE_EMPTY = f"{UNSURE} Nothing in your plan is active right now. Can you tell me a bit more?"
UNSURE_REMINDER = (
    f"{UNSURE} Tell me which reminder to change and the new time, "
    "or say “open reminders” to see them all."
)
UNSURE_OPEN = (
    "I’m not sure what to do with that, so I’ve left this as it was. Could you say it another way?"
)

OPEN_DRAFT = "Should I change the draft with that, or is it something separate?"

CLARIFICATIONS = {
    "action": "Which action did you mean?",
    "completed_action": "Which action did you finish?",
    "report_date": "What date did that happen?",
    "reminder_day": "What day would you like the reminder?",
    "reminder_time": "What time would you like the reminder?",
    "reminder_schedule": "When would you like the reminder?",
    "open_draft": OPEN_DRAFT,
}
NOTHING_SAVED = "I haven’t saved anything you’ve told me in this chat."
# Each save in a chat has its receipt, so this is true whatever was saved, here or before.
SAVED_IS_SHOWN = "Anything I’ve saved from this chat is shown above as saved."
# Wave does not judge, diagnose, advise or guess, however a question is asked.
CANNOT_ANSWER = "That’s not something I can answer, but I’m glad you brought it up."
# The same limit for a question about something in their plan, followed by what the plan says.
YOUR_CALL = "I can’t tell you what’s right for you there."
NOTE_QUESTION = "I can keep it as a note for your next session, if you’d like."
SCOPE = {
    "out_of_scope": "I can help with your Moodi check-ins, session tools and reminders.",
    "about_moodi": (
        "I can help with your mood check-ins, actions, notes, reminders and session prep. "
        "I show you a draft before I log anything, and what you save is in Journey."
    ),
}
STILL_HERE = "is still here, not saved yet."
LEFT_OUT = "Okay, I’ll leave that out."
REPORT_SUBJECTS = {"todo": "the to-do", "activity": "the activity", "practice": "the practice"}
REPORT_OUTCOMES = {
    "completed": "complete",
    "partly_completed": "partly done",
    "skipped": "skipped",
    "stopped_early": "stopped early",
}


def listed(items: list[str]) -> str:
    """One, two and three."""
    return " and ".join(filter(None, [", ".join(items[:-1]), items[-1]]))


def clarification_message(about: WaveClarification | None) -> str:
    return CLARIFICATIONS.get(about, "Which part should I help with?")


def mentions_self_harm(message: str) -> bool:
    return SELF_HARM.search(message) is not None


def fixed_reply(kind: str | None) -> str | None:
    return SCOPE.get(kind) or SUPPORT_MESSAGES.get(kind)


def cannot_answer(message: str) -> str:
    """For anything that would take a judgment, advice or a guess."""
    if MEDICATION.search(message):
        return SUPPORT_MESSAGES["medication_change"]
    return CANNOT_ANSWER


def day_name(day: date, today: date) -> str:
    if day == today:
        return "today"
    if day == today - timedelta(days=1):
        return "yesterday"
    return f"on {day:%B} {day.day}" + (f", {day.year}" if day.year != today.year else "")


def clock_label(time: str) -> str:
    """21:00 as 9:00 PM, the way the rest of the app shows a time."""
    hour, minute = map(int, time.split(":"))
    return f"{hour % 12 or 12}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def quoted(name: str) -> str:
    return f"“{name[:1].upper()}{name[1:]}”"


def action_status(item: dict, today: date) -> str:
    """How an action stands, from the plan and its confirmed entries as they were just read."""
    name = quoted(item["label"])
    logged = next((entry for entry in item["recent"] if entry["status"] == "confirmed"), None)
    last = ""
    if logged:
        last = day_name(date.fromisoformat(logged["date"]), today)
        if logged.get("outcome"):
            last += f", as {REPORT_OUTCOMES[logged['outcome']]}"
    if item["kind"] != "To-do":
        return (
            f"You last logged {name} {last}." if last else f"I can’t see a recent entry for {name}."
        )
    if item["completed"]:
        return f"{name} is marked complete{' for today' if item['repeat'] else ''}."
    state = "is still open" if item["available_today"] else "isn’t due today"
    return f"{name} {state}." + (f" You last logged it {last}." if last else "")


def reminder_status(
    name: str,
    rule: ActionSchedule | TodoReminderRule | RecurringReminderRule | None,
    today: date,
    *,
    on: bool,
) -> str:
    """When the stored reminder is set for, and whether it can go off at all."""
    if rule is None:
        return f"I can’t see a reminder for {name} here. Say “open reminders” to see them all."
    if isinstance(rule, ActionSchedule):
        if rule.alert == "off":
            return f"The reminder for {name} is off."
        last = rule.end_date if rule.repeat else rule.date
        if rule.alert == "custom" and rule.custom:
            last, when = rule.custom.date, f"{{day}} at {clock_label(rule.custom.time)}"
        else:
            early = {
                "before_15": "15 minutes before ",
                "before_60": "an hour before ",
                "before_day": "the day before at " if rule.repeat else "",
            }.get(rule.alert, "")
            clock = f"{early}{clock_label(rule.time or rule.date_only_time)}"
            if rule.repeat:
                when = f"{clock} ({repeat_label(rule)})" + (", until {day}" if last else "")
            else:
                last -= timedelta(days=rule.alert == "before_day")
                when = f"{clock} on {{day}}" if early else f"{{day}} at {clock}"
    elif rule.state != "enabled":
        return f"The reminder for {name} is {'paused' if rule.state == 'paused' else 'off'}."
    elif isinstance(rule, TodoReminderRule):
        last, when = rule.date, f"{{day}} at {clock_label(rule.time)}"
    else:
        often = {"daily": "every day", "weekdays": "weekdays"}.get(rule.cadence)
        often = often or f"{WEEKDAYS[rule.weekly_weekday].capitalize()}s"
        last, when = None, f"{often} at {clock_label(rule.time)}"
    if last:
        when = when.format(day=day_name(last, today).removeprefix("on "))
    verb = "was" if last and last < today else "is"
    off = "" if on else ", but reminders are turned off right now"
    return f"The reminder for {name} {verb} set for {when}{off}."


def saved_message(
    receipt: WaveReceipt | None, fallback: str, *, mood_summary: str | None = None
) -> str:
    message = fallback
    if receipt and receipt.kind == "mood":
        message = "I logged today’s mood."
        ratings = [
            f"{name} as {value}/10"
            for name, value in (
                ("mood", receipt.mood_value),
                ("energy", receipt.energy_value),
                ("sleep quality", receipt.sleep_quality_value),
                ("motivation", receipt.motivation_value),
            )
            if value is not None
        ]
        if ratings:
            message = f"I logged today’s {listed(ratings)}."
    elif receipt and receipt.kind == "note":
        message = (
            "I saved your note. You can edit it in Journey, or choose to bring it up "
            "when you prepare for your next session."
        )
    elif receipt and receipt.kind == "reminder" and receipt.time:
        when = clock_label(receipt.time)
        if receipt.day:
            when = f"{receipt.day:%B} {receipt.day.day} at {when}"
        message = f"I updated your reminder to {when}."
    elif receipt and receipt.kind in REPORT_SUBJECTS and receipt.outcome is not None:
        subject = REPORT_SUBJECTS[receipt.kind]
        message = f"I logged {subject} as {REPORT_OUTCOMES[receipt.outcome]}."
        if receipt.kind == "todo" and receipt.outcome == "completed":
            message = "I marked the to-do complete."

    # The summary is available on the saved entry. Preserve any existing fixed safety message
    # in chat without copying the generated recap into the confirmation.
    if mood_summary:
        for support in SUPPORT_MESSAGES.values():
            if mood_summary == support or mood_summary.endswith(f" {support}"):
                return f"{support}\n\n{message}"
    return message
