"""Decide whether the transcript really settles the next session.

The model proposes a day and time. Nothing is kept unless the cited turns show both people settling
that exact day, and a time they did not state clearly is left for the patient to choose.
"""

import re
from collections.abc import Iterable, Sequence
from datetime import date, time, timedelta

from app.core.logging import get_logger
from app.schemas.session_insights import NextSession
from app.services.spoken_schedule import Stated, plain, sentences, stated_days, stated_times

FURTHEST = timedelta(days=366)
# How far back to look for "in two weeks" before a bare weekday.
CONTEXT_TURNS = 6
_ABOUT_SESSION = re.compile(
    r"\b(?:meet|session|appointment|see you|see each other|next time|again|works?|suits?|instead|"
    r"make it|move|book|come (?:in|back)|same time|(?:how|what) about|let's|shall we|can we|"
    r"could we|then)\b"
)
_NAMES_SESSION = re.compile(r"\b(?:meet|session|appointment|see you|see each other|reschedule)\b")
# "You'll email your manager by Wednesday at noon" is a task, not the appointment.
_ANOTHER_PLAN = re.compile(
    r"\b(?:i|you|we)(?:'ll| will|'m going to|'re going to)\s+"
    r"(?!see|meet|be (?:here|back|there)|come|talk|speak|do|say|make it|go with|book|catch|"
    r"start|continue|have|pick|keep|stick)"
)
# "Before we meet, try it on Tuesday" is about a task too.
_UNTIL_THEN = re.compile(
    r"\b(?:before|until|till) (?:we (?:next )?meet|(?:our|the|your) next|next (?:session|time))\b"
)
_ACCEPTS = re.compile(
    r"\b(?:yes|yeah|yep|yup|sure|ok|okay|great|perfect|good|fine|works?|(?:it|that) does|sounds|"
    r"see you|absolutely|definitely|of course|lovely|brilliant|excellent|agreed|deal|confirmed|"
    r"alright|all right|i can|i'll be (?:here|there)|it is|happy with|suits?|thanks?|no problem|"
    r"looking forward|(?:until|till) then|let's do|booked|done|cool)\b"
)
_REFUSES = re.compile(
    r"^(?:no\b(?! problem| worries)|nope\b|sorry\b|i can't|i cannot|not really)|"
    r"\b(?:doesn't work|does not work|won't work|can't (?:do|make)|cannot (?:do|make)|"
    r"isn't good|not good)\b"
)
_TENTATIVE = re.compile(
    r"\b(?:maybe|perhaps|might|probably|possibly|hopefully|i think so|either|unless|"
    r"depend(?:s|ing)|assuming|as long as|provided|if i can|if possible|for now|"
    r"should (?:work|be (?:able|fine|ok|okay|good)))\b"
)
_UNSETTLED = re.compile(
    r"\b(?:(?:let me|i'll|i will|i'd|need to|have to|got to|can i|must)\s+(?:just\s+)?"
    r"(?:check|look at|confirm|see if|ask)|get back to you|not sure|don't know|do not know|"
    r"let you know(?! if (?:anything|something) (?:changes|comes up))|"
    r"pencil(?:l?ed)?|tentative(?:ly)?|provisional(?:ly)?|to be confirmed|"
    r"confirm (?:it )?(?:later|nearer|closer)|"
    r"(?:sort|figure|work) (?:it|that|the (?:day|time)) out)\b"
)
_CHANGES = re.compile(
    r"\b(?:can't (?:make|do)|cannot (?:make|do)|won't work|doesn't work|reschedule|"
    r"(?:need|have) to (?:move|change|cancel))\b"
)
_CONDITION = re.compile(r"\bif (?:you|anything|something|it)\b")
_IF_NEEDED = re.compile(r"\bif (?:anything|something)\b")
_CLOCK_PLACE = re.compile(
    r"\b(?:gmt|utc|bst|cet|cest|est|edt|cst|cdt|mst|mdt|pst|pdt|eastern|pacific|time ?zone)\b|"
    r"\b(?:\d|am|pm|noon|clock|morning|afternoon|evening)\s+(?:in\s+)?"
    r"(?!(?:next|same|this|that|the|some|any|every|each|last|of|at|on|for|is|it|good|a)\s)"
    r"(?:[a-z]+\s){1,2}time\b|\b(?:your|my|their) time\b"
)
logger = get_logger("services.next_session")


def verified_next_session(
    proposal: NextSession,
    segments: Sequence[dict[str, str]],
    session_date: date | None,
    points: Iterable[str] = (),
) -> NextSession | None:
    """The proposal as far as the transcript proves it, or None."""
    found, reason = _check(proposal, segments, session_date)
    if found:
        found = _as_written(found, points, session_date)
        reason = reason if found else "summary_differs"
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
    cited = sorted({positions[item] for item in proposal.source_ids})
    excerpt = plain(proposal.source_excerpt)
    if not excerpt or not any(excerpt in plain(segments[index]["text"]) for index in cited):
        return None, "excerpt_not_found"
    if session_date and not session_date < proposal.date <= session_date + FURTHEST:
        return None, "date_out_of_range"

    window = segments[max(0, cited[0] - CONTEXT_TURNS) : cited[-1] + 1]
    context = " ".join(segment["text"] for segment in window)

    def mentions(index: int) -> tuple[list[Stated[date]], list[Stated[time]], bool]:
        """What this turn says about when to meet, and whether it leaves that open."""
        days: list[Stated[date]] = []
        times: list[Stated[time]] = []
        tentative = False
        for sentence in sentences(segments[index]["text"]):
            found = _appointment_words(sentence, session_date, context)
            tentative |= any(found) and _TENTATIVE.search(sentence) is not None
            days += found[0]
            times += found[1]
        return days, times, tentative

    named = [index for index in cited if any(mentions(index)[:2])]
    if not named:
        return None, "day_not_settled"
    last = named[-1]
    role = segments[last]["role"]
    # The model may cite the proposal and leave out the reply that settled it.
    reply = last + 1 if segments[last + 1 : last + 2] else None
    if reply and segments[reply]["role"] == role:
        reply = None
    answered = reply is not None and _accepts(segments[reply]["text"])
    confirms = (
        not segments[last]["text"].rstrip().endswith("?")
        and _accepts(segments[last]["text"])
        and any(segments[index]["role"] != role for index in cited if index < last)
        and not (reply and _declines(segments[reply]["text"]))
    )
    if not answered and not confirms:
        return None, "not_accepted"

    # Whatever came after the agreement can only confirm it or change it.
    turns = [index for index in cited if index <= last] + ([reply] if reply else [])
    if any(_unsettled(segments[index]["text"]) for index in turns):
        return None, "unsettled"
    said = [mentions(index) for index in turns]
    if any(tentative for _, _, tentative in said):
        return None, "tentative"
    days = [item for turn_days, _, _ in said for item in turn_days]
    times = [item for _, turn_times, _ in said for item in turn_times]

    later = [
        sentence
        for index, segment in enumerate(segments[turns[-1] + 1 :])
        for sentence in sentences(segment["text"])
        if not _CONDITION.search(sentence)
        and (
            _NAMES_SESSION.search(sentence)
            # Right after the agreement, any other day or time is likely a change to it.
            or (index < 3 and any(_appointment_words(sentence, session_date, context)))
        )
    ]
    if any(_UNSETTLED.search(item) or _CHANGES.search(item) for item in later):
        return None, "changed_later"
    after = [_appointment_words(item, session_date, context) for item in later]
    later_days = [day for its_days, _ in after for day in its_days]
    if not _settled(proposal.date, days) or not _allows(proposal.date, later_days):
        return None, "day_not_settled"

    if proposal.time is None:
        return proposal, None
    clock = time.fromisoformat(proposal.time)
    later_times = [item for _, its_times in after for item in its_times]
    spoken = " ".join(plain(segments[index]["text"]) for index in turns)
    if _CLOCK_PLACE.search(spoken) or not _settled(clock, times) or not _allows(clock, later_times):
        return proposal.model_copy(update={"time": None}), "time_not_settled"
    return proposal, None


def _accepts(text: str) -> bool:
    statements = [item for item in sentences(text) if not item.endswith("?")]
    return bool(
        statements
        and any(_ACCEPTS.search(item) for item in statements)
        and not _declines(text)
        and not _TENTATIVE.search(statements[0])
        and (not re.search(r"\bif\b", statements[0]) or _IF_NEEDED.search(statements[0]))
    )


def _declines(text: str) -> bool:
    return _unsettled(text) or any(_REFUSES.search(item) for item in sentences(text))


def _unsettled(text: str) -> bool:
    return any(_UNSETTLED.search(item) and not _IF_NEEDED.search(item) for item in sentences(text))


def _appointment_words(
    sentence: str, session_date: date | None, context: str
) -> tuple[list[Stated[date]], list[Stated[time]]]:
    """The days and times this sentence gives for the session, not for a task."""
    if _UNTIL_THEN.search(sentence):
        return [], []
    plan = _ANOTHER_PLAN.search(sentence)
    if plan:
        # "See you Sunday at 4 pm, and you'll email her by Wednesday" still names the session.
        sentence = sentence[: plan.start()]
        if not _NAMES_SESSION.search(sentence):
            return [], []
    days = stated_days(sentence, session_date, context)
    times = stated_times(sentence)
    if times or len(sentence.split()) <= 6 or _ABOUT_SESSION.search(sentence):
        return days, times
    return [], []


def _settled[T](value: T, stated: list[Stated[T]]) -> bool:
    """It was said exactly, and what was said last still allows it."""
    return any(item.is_exactly(value) for item in stated) and value in stated[-1].candidates


def _allows[T](value: T, stated: list[Stated[T]]) -> bool:
    return all(value in item.candidates for item in stated)


def _as_written(
    offer: NextSession, points: Iterable[str], session_date: date | None
) -> NextSession | None:
    """A summary point about the session that says something else wins over the proposal."""
    for point in points:
        for sentence in sentences(point):
            days = stated_days(sentence, session_date)
            if not days or not _NAMES_SESSION.search(sentence):
                continue
            if not _allows(offer.date, days):
                return None
            if offer.time and not _allows(time.fromisoformat(offer.time), stated_times(sentence)):
                offer = offer.model_copy(update={"time": None})
    return offer


def agreed_in_summary(
    offer: NextSession,
    items: Iterable[tuple[str | None, str | None]],
    session_date: date | None,
) -> NextSession | None:
    """The offer after the patient's edits. `items` are each point's original and current text."""
    items = list(items)

    def names_it(text: str | None) -> bool:
        return any(
            day.is_exactly(offer.date)
            for sentence in sentences(text or "")
            for day in stated_days(sentence, session_date)
        )

    if any(names_it(original) and not names_it(current) for original, current in items):
        return None
    return _as_written(offer, [current for _, current in items if current], session_date)
