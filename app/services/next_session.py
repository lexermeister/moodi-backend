"""Decide whether the session really settled when the client and therapist meet again.

The model proposes a day and time. They are offered only when three things agree: the therapist
names their next meeting and its day, the client answers with a plain yes, and the summary's own
point says the same. Both turns may use only the few words below, so a task, another person's
appointment, a condition or a change of mind is never read as an agreement. Anything unfamiliar
means no offer, and the patient can still set the date in Journey.
"""

import re
from collections.abc import Iterable, Sequence
from datetime import date, time, timedelta

from app.core.logging import get_logger
from app.schemas.session_insights import NextSession
from app.services.spoken_schedule import (
    DATE_WORDS,
    DAY_NAME,
    plain,
    sentences,
    stated_days,
    stated_times,
)

FURTHEST = timedelta(days=366)
# How far back to look for "in two weeks" before a bare weekday.
CONTEXT_TURNS = 6
_NUMBER = re.compile(r"\d[\d:./-]*(?:st|nd|rd|th)?")
_CLOCK_WORDS = (
    "am pm noon midday o'clock clock half past quarter morning afternoon evening about around "
    "today tomorrow day week weeks time same next this"
)
_MEETING_WORDS = (
    "a again and appointment are at be can could do does for from good great how i i'll in is it "
    "it's let's me meet of ok okay on our right see session shall so still suit suits that that's "
    "the then to us we we'll well will with work works you alright"
)
_YES_WORDS = (
    "yes yeah yep yup sure ok okay great perfect good fine lovely brilliant excellent agreed "
    "absolutely definitely works does"
)
_YES = frozenset(_YES_WORDS.split())
_ASKING = DATE_WORDS | frozenset(f"{_CLOCK_WORDS} {_MEETING_WORDS}".split())
_ANSWERING = _ASKING | _YES | {"thank", "thanks", "there", "here", "sounds"}
# "May" and "could" also hedge: "we may meet", "that could work". "Could we meet?" only asks.
_HEDGE = re.compile(
    r"\bcould\b(?! (?:we|i)\b)|(?<!\d )(?<!of )(?<!(?:st|nd|rd|th) )\bmay\b(?! (?:the )?\d)"
)
_SURE_TO_COME = re.compile(r"\b(?:see you|i'll be (?:here|there))\b")
# Maya says this after her yes. It takes the next meeting for granted.
_REMARK = re.compile(
    r"(?:at least )?(?:this|next) time we won't be starting from (?:nothing|scratch)[.!]?"
)
# Only the two of them: "see you", "we meet" or "our next session". Never "your appointment".
_WE_MEET = re.compile(
    r"\bsee you\b|\b(?:we|we'll|let's)(?: \w+){0,2} meet\b|"
    r"\bour (?:next )?(?:session|appointment)\b"
)
_NAMES_SESSION = re.compile(r"\b(?:meet|meeting|session|appointment|see you)\b")
# After the agreement, any of these may take it back.
_DOUBT = re.compile(
    r"\b(?:if|unless|pending|depend\w*|maybe|perhaps|might|possibly|probably|hopefully|actually|"
    r"sorry|wait|hold on|hang on|instead|after all|another (?:day|time)|that (?:day|time)|"
    r"cancel\w*|reschedul\w*|postpon\w*|mov(?:e|ed|ing)|chang\w*|check(?![ -]in)\w*|confirm\w*|"
    r"away|busy|holiday|let you know|get back to|no|not|never|cannot)\b|n't\b"
)
# The meeting stands right before its day, so "meet your sister on Sunday" is not this point.
_POINT = re.compile(
    r"\b(?:meet(?: again)?(?: with your therapist)?|(?:next|our) (?:session|appointment)(?: is)?)"
    rf"[:,]? (?:on |at |for )?(?={DAY_NAME}\b|\d{{4}}-|\d{{1,2}}(?::\d\d)? (?:am|pm)\b)"
)
_SOMEONE_ELSE = re.compile(r"\bwith (?!your therapist\b)")
logger = get_logger("services.next_session")


def verified_next_session(
    proposal: NextSession,
    segments: Sequence[dict[str, str]],
    session_date: date | None,
    points: Iterable[str],
) -> NextSession | None:
    """The proposal as far as the transcript and the summary prove it, or None."""
    found, reason = _check(proposal, segments, session_date)
    if found:
        found = agreed_in_summary(found, points, session_date)
        reason = reason if found else "not_in_summary"
    if reason:
        logger.info(
            "Did not use everything proposed for the next session. | "
            "event=next_session_checked offered=%s reason=%s",
            found is not None,
            reason,
        )
    return found


def _check(
    proposal: NextSession, segments: Sequence[dict[str, str]], session_date: date | None
) -> tuple[NextSession | None, str | None]:
    positions = {segment["id"]: index for index, segment in enumerate(segments)}
    if not proposal.source_ids or not set(proposal.source_ids) <= set(positions):
        return None, "unknown_source"
    cited = {positions[item] for item in proposal.source_ids}
    excerpt = plain(proposal.source_excerpt)
    if not excerpt or not any(excerpt in plain(segments[index]["text"]) for index in cited):
        return None, "excerpt_not_found"
    if session_date and not session_date < proposal.date <= session_date + FURTHEST:
        return None, "date_out_of_range"

    therapist = [index for index in cited if segments[index]["role"] == "therapist"]
    named = [index for index in therapist if _WE_MEET.search(plain(segments[index]["text"]))]
    if not named:
        return None, "meeting_not_named"
    # One person can hold several segments in a row, and the last one can change the first.
    replied = [index for index in named if _next_speaker(segments, index) < len(segments)]
    if not replied:
        return None, "not_accepted"
    start = max(replied)
    answer = _next_speaker(segments, start)
    after = _next_speaker(segments, answer)
    asked = _spoken(segments[start:answer])
    if not all(_only(item, _ASKING) for item in asked):
        return None, "meeting_not_plain"
    if segments[answer]["role"] != "client":
        return None, "not_accepted"
    answered = _spoken(segments[answer:after])
    if not _says_yes(answered):
        return None, "not_accepted"
    others = (index for index in range(start, -1, -1) if segments[index]["role"] != "therapist")
    if any(_DOUBT.search(item) for item in _spoken(segments[next(others, -1) + 1 : start])):
        return None, "unsettled"

    context = " ".join(item["text"] for item in segments[max(0, start - CONTEXT_TURNS) : answer])

    def days(spoken: list[str]) -> list[bool]:
        return [
            day.is_exactly(proposal.date)
            for item in spoken
            for day in stated_days(item, session_date, context)
        ]

    if not any(days([item for item in asked if _WE_MEET.search(item)])):
        return None, "day_not_settled"
    later = _spoken(segments[after:])
    if not all(days(asked + answered)):
        return None, "day_not_settled"
    if not all(days(later)) or any(_DOUBT.search(item) for item in later):
        return None, "changed_later"

    if proposal.time is None:
        return proposal, None
    clock = time.fromisoformat(proposal.time)
    times = [said.is_exactly(clock) for item in asked + answered for said in stated_times(item)]
    if not times or not all(times):
        return proposal.model_copy(update={"time": None}), "time_not_settled"
    if not all(said.is_exactly(clock) for item in later for said in stated_times(item)):
        return None, "changed_later"
    return proposal, None


def _next_speaker(segments: Sequence[dict[str, str]], start: int) -> int:
    """Where someone else starts to speak, or the end."""
    return next(
        (
            index
            for index in range(start, len(segments))
            if segments[index]["role"] != segments[start]["role"]
        ),
        len(segments),
    )


def _spoken(segments: Sequence[dict[str, str]]) -> list[str]:
    return [sentence for segment in segments for sentence in sentences(segment["text"])]


def _only(sentence: str, allowed: frozenset[str]) -> bool:
    words = (word.strip(",.;:!?-") for word in sentence.split())
    return not _HEDGE.search(sentence) and all(
        not word or word in allowed or _NUMBER.fullmatch(word) for word in words
    )


def _says_yes(answered: list[str]) -> bool:
    """A yes first, and then nothing that could qualify it."""
    if not answered or any(item.endswith("?") for item in answered):
        return False
    first, *rest = answered
    agrees = _YES & {word.strip(",.;:!-") for word in first.split()} or _SURE_TO_COME.search(first)
    return bool(agrees) and all(
        _only(item, _ANSWERING) for item in (first, *(x for x in rest if not _REMARK.fullmatch(x)))
    )


def agreed_in_summary(
    offer: NextSession, points: Iterable[str], session_date: date | None
) -> NextSession | None:
    """The offer as far as the summary, with the patient's own edits, still says it."""
    written = [
        sentence
        for point in points
        for sentence in sentences(point)
        if _NAMES_SESSION.search(sentence) and stated_days(sentence, session_date)
    ]
    if not any(_POINT.search(sentence) for sentence in written):
        return None
    if any(rule.search(item) for item in written for rule in (_DOUBT, _HEDGE, _SOMEONE_ELSE)):
        return None
    days = [day for sentence in written for day in stated_days(sentence, session_date)]
    if not all(day.is_exactly(offer.date) for day in days):
        return None
    if offer.time is None:
        return offer
    clock = time.fromisoformat(offer.time)
    times = [said.is_exactly(clock) for sentence in written for said in stated_times(sentence)]
    return offer if times and all(times) else offer.model_copy(update={"time": None})
