"""Decide whether a friendly reminder line may be shown.

The model says the person's reason in its own warm words. First it has to point at the exact words
it started from, and those have to be a plain, complete reason. Then the line itself is screened.
These are English pattern checks, not proof of meaning. They cannot tell whether a friendly line
still means the same thing, and they miss a name in lower case or at the start of a sentence, and
any sensitive phrase outside the list. ReminderContextService also asks for a second opinion.
"""

import re
from collections.abc import Iterator, Sequence

from app.schemas.reminder_context import ReminderContextReply

MAX_LINE_LENGTH = 160
WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
SENTENCE_END = re.compile(r"[.!?;\n]+")

# Diagnoses, medication and crisis details never belong in a scheduled sentence. Agreements that
# mention them are not sent for wording either.
SENSITIVE = re.compile(
    r"\b(?:diagnos\w*|disorder\w*|depress\w*|bipolar|schizo\w*|psycho(?:sis|tic)\w*|ptsd|ocd|adhd"
    r"|trauma\w*|panic\w*|suicid\w*|self[- ]?harm\w*|hurt(?:ing)? (?:my|your)self|kill\w*"
    r"|overdos\w*|medicat\w*|medicines?|pills?|tablets?|dos(?:e|es|age|ages)|prescri\w*"
    r"|antidepressants?|addict\w*|relaps\w*|abus\w*|assault\w*|crisis"
    r"|end(?:ing)? (?:it all|(?:my|your) life)|die[ds]?|dying|dead|hopeless|worthless|numb)\b",
    re.I,
)

# Turned around, these say the opposite. "He" and "she" lose the person they refer to.
REVERSAL = (
    r"\b(?:no|not|never|none|nobody|nothing|neither|nor|cannot|without|against|unless|except"
    r"|instead|rather|less|fewer|hardly|barely|rarely|avoid\w*|stop\w*|quit\w*|skip\w*"
    r"|prevent\w*|reduc\w*|worr\w*|afraid|fear\w*|dread\w*|hat(?:e|es|ed|ing)|dislik\w*"
    r"|refus\w*|(?:tired|sick) of|he|him|his|she|her|hers)\b|n't\b"
)
# Contrast, doubt and questions are fine in a friendly line but make poor evidence for one.
DOUBT = (
    r"\b(?:only|but|although|though|however|if|maybe|perhaps|might|possibly|unsure"
    r"|(?:used|tends?|tended|seem\w*|start\w*|beg[aiu]n\w*|forg[eo]t\w*|fail\w*|struggl\w*"
    r"|about|hard|difficult|me|us|them) to)\b|\?"
)
REVERSED = re.compile(REVERSAL, re.I)
UNCLEAR = re.compile(f"{REVERSAL}|{DOUBT}", re.I)
SELF = re.compile(r"\b(?:I|me|my|mine|myself)\b", re.I)
OTHER = re.compile(r"\b(?:you|your|yours|yourself)\b", re.I)

# A reason has to say that it is one. "Feel rushed" alone could be a goal or the problem.
REASON = re.compile(
    r"(?:in order )?to (?!(?:the|an?|my|your|our|their|this|that|it)\b)\w"
    r"|because \w|so (?:that )?(?:I|you) (?:can|could|feel|have|get)\b",
    re.I,
)
# "Because my boss wants people to work late" does not mean "to work late". The first reason counts.
EARLIER_REASON = re.compile(
    rf"(?<!going )(?<!want )(?<!plan )(?<!like )(?<!try )\b(?:{REASON.pattern})", re.I
)
# Also keeps out a name at the start of a topic, where every word has a capital letter.
TOPIC = re.compile(r"(?:how|what|why|when|where|whether|your|my|the|an?) \w", re.I)

UNSUITABLE = re.compile(
    # Markup and links.
    r"https?:|www\.|[{}<>\[\]|*#@\\`]"
    # The saved schedule owns every day, time and repeat. The person can change it after agreeing.
    r"|\b(?:today|tonight|yesterday|tomorrow|noon|midnight|daily|weekly|monthly|week(?:day|end)s?"
    r"|(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
    r"|january|february|april|june|july|august|september|october|november|december"
    r"|(?:every|each|last|next|this)\s+(?:day|night|morning|afternoon|evening|week|month|year)s?"
    r"|(?:once|twice|times)\s+(?:a|an|per|each|every)\s+\w+"
    r"|\d{1,2}[:.]\d{2}|\d{1,2}\s*[ap]\.?m|\d{1,2}(?:st|nd|rd|th)"
    r"|(?:march|may)\s+\d{1,2}|\d{1,2}\s+(?:march|may))\b|\bo'clock\b"
    # Pressure, and promises or commitments.
    r"|\b(?:should|must|(?:need|have|ought) to|make sure|(?:I|you)(?:'ll| will))\b"
    # Moodi is not part of the plan.
    r"|\b(?:we|us|our|ours)\b",
    re.I,
)
AMOUNTS = frozenset(
    WORD.findall(
        "one two three four five six seven eight nine ten eleven twelve half couple few several "
        "once twice hour hours"
    )
)


class UngroundedReminderError(ValueError):
    """The message is fixed text, so it is safe to log."""


def is_sensitive(text: str) -> bool:
    return SENSITIVE.search(text) is not None


def is_usable(source: str) -> bool:
    """Whether a source is plain enough to quote in part. Others are not sent for wording."""
    text = source.replace("’", "'")
    # With both "I" and "you", it is unclear which one is the person.
    mixed = SELF.search(text) and OTHER.search(text)
    return not (is_sensitive(text) or UNCLEAR.search(text) or mixed)


def is_quote(words: str, source: str) -> bool:
    """Whether the source says this as written, in more than a word or two."""
    return len(_words(words)) > 2 and _tidy(words).lower().rstrip(" .!?;") in _tidy(source).lower()


def grounded_text(
    reply: ReminderContextReply, sources: Sequence[str], *, step: str = ""
) -> str | None:
    """Return the friendly line, or None when the model had nothing to add.

    `step` is the current saved action. Without one, the reminder is for a session and the reason
    is a topic the person wants to bring.
    """
    reason, text = _tidy(reply.reason or "").rstrip(" .!?;"), _tidy(reply.text or "")
    if not reason or not text:
        return None
    if not _is_evidence(reason, sources, step):
        raise UngroundedReminderError("The reason is not one plain, complete statement.")

    names = {name for source in (step, *sources) for name in _names(source)}
    if (
        len(text) > MAX_LINE_LENGTH
        or is_sensitive(text)
        or any(pattern.search(text) for pattern in (REVERSED, UNSUITABLE, SELF))
        or any(True for _ in _names(text))
        or names.intersection(_words(text))
        # "One" is mostly a figure of speech here, as in "this one is for you".
        or _amounts(text) - _amounts(f"{step} {reason}") - {"one"}
    ):
        raise UngroundedReminderError("The line has wording that never belongs on a card.")
    return text


def _is_evidence(reason: str, sources: Sequence[str], step: str) -> bool:
    return (
        (REASON if step else TOPIC).match(reason) is not None
        and _is_whole(reason, sources, topic=not step)
        and not UNSUITABLE.search(reason)
        and not any(True for _ in _names(reason))
        # A reason can outlive an edit to the step, so it may not bring an old amount back.
        and not (step and _amounts(reason) - _amounts(step))
    )


def _is_whole(reason: str, sources: Sequence[str], *, topic: bool) -> bool:
    """Whether a source says this, from the start of its reason to the end of its sentence."""
    for source in filter(is_usable, sources):
        for statement in map(_tidy, SENTENCE_END.split(source)):
            before, quote = statement[: -len(reason)], statement[-len(reason) :]
            if quote.lower() == reason.lower() and (
                not before
                or (not topic and before.endswith(" ") and not EARLIER_REASON.search(before))
            ):
                return True
    return False


def _tidy(text: str) -> str:
    return " ".join(text.replace("’", "'").split())


def _words(text: str) -> list[str]:
    return [word.split("'")[0] for word in WORD.findall(_tidy(text).lower())]


def _amounts(text: str) -> set[str]:
    return {word for word in _words(text) if word in AMOUNTS or re.search(r"\d", word)}


def _names(text: str) -> Iterator[str]:
    """Capitalized words inside a sentence, which could be somebody's name."""
    for statement in SENTENCE_END.split(text):
        for word in WORD.findall(_tidy(statement))[1:]:
            base = word.split("'")[0]
            if word != word.lower() and base != "I":
                yield base.lower()
