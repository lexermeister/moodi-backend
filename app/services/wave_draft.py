"""Show someone exactly what Wave would save, and recognise a clear yes to it.

A draft is the only way to a write. The planner fills one in; it can never confirm one.
"""

import re
from collections.abc import Sequence
from datetime import date
from typing import Literal

from app.schemas.wave import WaveDraft, WaveDraftKind, WaveDraftLine, WaveReply
from app.services.wave_ui import confirm_offer, sentence

LOOKS_RIGHT = "Does this look right?"
EDIT = "What would you like to change?"
WANT_TO_ADD = "Want to add"
ADD = "Go ahead. What would you like to add?"

_SAVE = (
    r"(?:(?:please )?(?:you can )?(?:just )?(?:save|log)"
    r"(?: (?:it|that|this|them|the note|my mood))?(?: as (?:it )?is)?)"
)
_YES = (
    r"(?:yes|yep|yeah|yup|sure|ok|okay|correct|confirmed?|perfect|"
    r"(?:it |that |this )?looks (?:good|right|fine)|(?:that.s|that is) (?:right|correct|it|fine)|"
    r"go ahead|please do)"
)
_POLITE = r"(?:please|thanks|thank you|and|then)"
# The whole message has to be a yes. "Yes, but energy was lower" is a change.
_ONLY_YES = re.compile(
    rf"(?:{_YES}|{_SAVE})(?:[\s,.!]+(?:{_YES}|{_SAVE}|{_POLITE}))*[\s.!]*", re.IGNORECASE
)
_NAMED = re.compile(r"\b(?:the note|my mood)\b", re.IGNORECASE)
_SAYS_SAVE = re.compile(rf"\b{_SAVE}\b", re.IGNORECASE)
_NO = re.compile(r"(?:no|nope|not quite|not really)[\s.!]*", re.IGNORECASE)
NOTHING_MORE = re.compile(
    r"(?:skip(?: (?:it|that))?|nothing else|nothing more|that.s all|no(?: thanks)?|nope|"
    r"i.d rather not)[\s.!]*",
    re.IGNORECASE,
)


def read_answer(
    message: str, question: str, kind: Literal["mood", "note", "report"]
) -> Literal["save", "add", "edit", "done"] | None:
    """What a short reply to an open draft means. None is anything else, for the planner."""
    named = _NAMED.search(message)
    if named and named[0].casefold().split()[-1] != kind:
        # “Log my mood” beside a walk is about a check-in, never a yes to the walk.
        return None
    checking = question.startswith(LOOKS_RIGHT)
    if _ONLY_YES.fullmatch(message):
        if checking or _SAYS_SAVE.search(message):
            return "save"
        # "Yes" to "Want to add your energy?" is not a yes to saving.
        return "add" if question.startswith(WANT_TO_ADD) else None
    if checking and _NO.fullmatch(message):
        return "edit"
    return "done" if NOTHING_MORE.fullmatch(message) else None


def want_to_add(details: list[str]) -> str:
    return f"{WANT_TO_ADD} {' or '.join(details)}? You can also save this as it is."


def draft_reply(
    kind: WaveDraftKind,
    title: str,
    day: date,
    lines: list[tuple[str, str | None]],
    prompt: str,
) -> WaveReply:
    return WaveReply(
        message=prompt,
        waiting=True,
        can_skip=True,
        offer=confirm_offer(),
        draft=WaveDraft(
            kind=kind,
            title=sentence(title),
            day=day,
            lines=[WaveDraftLine(label=label, value=value) for label, value in lines if value],
        ),
    )


def _plain(text: str) -> str:
    text = text.translate(str.maketrans("’‘“”", "''\"\""))
    return re.sub(r"\s+", " ", text).casefold().strip(" \t\n\"'.,;:!?")


def add_words(old: str | None, new: str | None, limit: int, *, replace: bool) -> str | None:
    """A later detail joins what they already said. An edit takes its place."""
    if not old or not new:
        text = new or old
    elif replace or same_words(old, new):
        text = new
    else:
        text = old if same_words(new, old) else f"{old}\n{new}"
    return text[:limit].strip() if text else None


def left_out(field: str, remove: Sequence[str], old: str | None, new: str | None) -> bool:
    """Whether a removal stands. With new words for the same field, they meant to replace it."""
    return field in remove and not (new and not same_words(new, old or ""))


def same_words(part: str, whole: str) -> bool:
    return _plain(part) in _plain(whole)


def own_words(text: str | None, said: list[str]) -> str | None:
    """Text the planner picked out, but only if the person really wrote it."""
    if not text or not _plain(text):
        return None
    return text.strip() if any(same_words(text, message) for message in said) else None
