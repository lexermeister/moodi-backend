"""Render Wave messages from server outcomes and bounded planner reply kinds."""

from app.schemas.wave import WaveClarification, WaveReceipt
from app.services.mood_preparation import SUPPORT_MESSAGES

LEFT_UNLOGGED = "Of course. I’ll leave it unlogged."

CLARIFICATIONS = {
    "action": "Which action did you mean?",
    "completed_action": "Which action did you finish?",
    "report_date": "What date did that happen?",
    "reminder_day": "What day would you like the reminder?",
    "reminder_time": "What time would you like the reminder?",
    "reminder_schedule": "When would you like the reminder?",
}
REPORT_SUBJECTS = {"todo": "the to-do", "activity": "the activity", "practice": "the practice"}
REPORT_OUTCOMES = {
    "completed": "complete",
    "partly_completed": "partly done",
    "skipped": "skipped",
    "stopped_early": "stopped early",
}


def clarification_message(about: WaveClarification | None) -> str:
    return CLARIFICATIONS.get(about, "Which part should I help with?")


def fixed_reply(kind: str | None) -> str | None:
    if kind == "out_of_scope":
        return "I can help with your Moodi check-ins, session tools and reminders."
    return SUPPORT_MESSAGES.get(kind)


def saved_message(
    receipt: WaveReceipt | None, fallback: str, *, mood_summary: str | None = None
) -> str:
    message = fallback
    if receipt and receipt.kind == "mood":
        message = "I logged today’s mood."
        if receipt.mood_value is not None:
            message = f"I logged today’s mood as {receipt.mood_value}/10."
    elif receipt and receipt.kind == "reminder" and receipt.time:
        when = receipt.time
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
