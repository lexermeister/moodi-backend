"""Offer to keep something a person shared as their own dated note.

The note holds their words, never the planner's. It is not an action, a mood check-in or advice.
"""

import re
from datetime import date, timedelta

from app.schemas.journey_notes import MAX_NOTE
from app.schemas.wave import PendingWaveNote, WaveDecision, WaveReply
from app.services.wave_draft import (
    LOOKS_RIGHT,
    add_words,
    draft_reply,
    own_words,
    want_to_add,
)
from app.services.wave_ui import note_consent_offer

INVITE = (
    "If you’d like, I can help you note what happened and how you felt, "
    "so you can bring it up in your next session."
)
NO_MATCH = (
    "That isn’t one of your current actions, so I haven’t logged it. "
    "I can keep it as a note for your next session, if you’d like."
)
NO_MATCH_DECLINED = "Thanks for telling me. That isn’t one of your current actions."
ASK = "What would you like the note to say?"
TOO_LONG = (
    "That’s more than one note can hold, so I left the last part out. "
    "You can save this one and start another."
)
EDIT_NOTE = "Send the note as you’d like it to read."
LEFT_UNSAVED = "Of course. I haven’t saved anything."
# The planner may write one warm sentence. It may not claim an action, advise or ask.
NOT_LISTENING = re.compile(
    r"\?|\b(?:sav(?:e|ed|ing)|logg?(?:ed|ing)?|not(?:e|ed|ing)|record(?:ed|ing)?|added|sent|told|"
    r"shared|remind\w*|alert\w*|schedul\w*|diagnos\w*|symptom\w*|disorder\w*|therap\w*|"
    r"should|must|need to|have to|try|recommend\w*|suggest\w*)\b",
    re.IGNORECASE,
)


def heard(text: str | None) -> str:
    text = (text or "").strip()
    return "Thanks for telling me." if not text or NOT_LISTENING.search(text) else text


def note_day(decision: WaveDecision, today: date) -> date:
    """The day it happened, or today for something that is still ahead."""
    return min(today, decision.todo_date or today + timedelta(days=decision.day_offset or 0))


def first_words(decision: WaveDecision, said: list[str]) -> str | None:
    words = own_words(decision.note_text, said)
    if words or not said:
        return words
    # "Make a note for me" has nothing to write down yet. Anything else is what they just said.
    return None if decision.note_requested and not decision.note_text else said[-1].strip()


def invite(message: str) -> WaveReply:
    return WaveReply(message=message, waiting=True, can_skip=True, offer=note_consent_offer())


def collect_note(
    pending: PendingWaveNote,
    decision: WaveDecision,
    said: list[str],
    *,
    editing: bool = False,
) -> tuple[PendingWaveNote, WaveReply]:
    # While they rewrite it, the whole message is the note.
    rewritten = editing and bool(said) and not decision.remove
    added = said[-1] if rewritten else own_words(decision.note_text, said)
    text = add_words(pending.text, added, 2 * MAX_NOTE + 1, replace=rewritten)
    # Never cut their words to make them fit.
    full = bool(text) and len(text) > MAX_NOTE
    if full:
        text = pending.text
    feeling = own_words(decision.note_feeling, said) or pending.feeling
    pending = pending.model_copy(
        update={
            "consented": True,
            "text": text,
            "feeling": None if "feeling" in decision.remove else feeling,
        }
    )
    if not pending.text:
        return pending, WaveReply(message=ASK, waiting=True, can_skip=True, compose="")
    ask = not (pending.feeling or pending.asked_details)
    pending.asked_details = True
    return pending, draft_reply(
        "note",
        "Note",
        pending.day,
        [("Note", pending.text), ("How you felt", pending.feeling)],
        TOO_LONG if full else want_to_add(["how you felt"]) if ask else LOOKS_RIGHT,
    )
