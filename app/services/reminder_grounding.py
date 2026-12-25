"""Decide whether a generated reminder sentence only repeats what the person agreed.

A rejected sentence is replaced by neutral wording, so each rule prefers a false alarm to an
invented commitment, a reversed one, or advice.
"""

import re
from collections.abc import Iterable, Sequence

from app.schemas.reminder_context import ReminderContextReply

WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
NEGATION = re.compile(r"\b(?:no|not|never|without|avoid\w*|stop\w*)\b|n['’]t\b", re.I)
SENTENCE_END = re.compile(r"[.!?;\n]+")
PURPOSE = re.compile(r"\b(?:because|since|in order to|so (?:that|you))\b", re.I)

# Diagnoses, medication and crisis details never belong in a scheduled sentence. Agreements that
# mention them are not sent for wording either.
SENSITIVE = re.compile(
    r"\b(?:diagnos\w*|disorder\w*|depress\w*|bipolar|schizo\w*|psycho(?:sis|tic)\w*|ptsd|ocd|adhd"
    r"|trauma\w*|panic\w*|suicid\w*|self[- ]?harm\w*|hurt(?:ing)? (?:my|your)self|kill\w*"
    r"|overdos\w*|medicat\w*|medicines?|pills?|tablets?|dos(?:e|es|age|ages)|prescri\w*"
    r"|antidepressants?|addict\w*|relaps\w*|abus\w*|assault\w*|crisis)\b",
    re.I,
)

# The saved schedule owns every day, time and repeat. The person can change it after agreeing.
SCHEDULE = re.compile(
    r"\b(?:today|tonight|yesterday|tomorrow|noon|midnight|daily|weekly|monthly|week(?:day|end)s?"
    r"|(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
    r"|january|february|april|june|july|august|september|october|november|december"
    r"|(?:every|each|last|next|this)\s+(?:day|night|morning|afternoon|evening|week|month|year)s?"
    r"|(?:once|twice|times)\s+(?:a|an|per|each|every)\s+\w+"
    r"|\d{1,2}[:.]\d{2}|\d{1,2}\s*[ap]\.?m|\d{1,2}(?:st|nd|rd|th)"
    r"|(?:march|may)\s+\d{1,2}|\d{1,2}\s+(?:march|may))\b"
    r"|\bo['’]clock\b",
    re.I,
)
DIRECTIVE = re.compile(
    r"\byou\s+(?:should|must|need\s+to|have\s+to|ought\s+to)\b|\bmake\s+sure\b"
    r"|\bdon['’]t\s+forget\b",
    re.I,
)
MARKUP = re.compile(r"https?:|www\.|[{}<>\[\]|*#@\\`]", re.I)
FIRST_PERSON = re.compile(r"\b(?:I|me|my|mine|myself|we|us|our|ours)\b", re.I)

AMOUNTS = frozenset(
    WORD.findall(
        "one two three four five six seven eight nine ten eleven twelve half couple few several "
        "once twice hour hours"
    )
)

# Words that invite or connect without adding a fact. Everything else, including every amount,
# time of day and negation, has to come from the agreement.
INVITATION = frozenset(
    WORD.findall(
        """
        a an the this that these it its you your yours yourself and or but so because since if when
        while as of in on at to for from with by about into up what how which
        is are was were be been being am do does did have has had will would could can may might
        agree agreed choose chose chosen pick picked plan planned decide decided say said mention
        mentioned want wanted wish wished mean meant add added
        ready now still step moment time begin start take go try open look feel feels right good
        okay here there remember reminder rush whenever something like
        session next bring back talk discuss prepare review moodi
        """
    )
)


class UngroundedReminderError(ValueError):
    """The message is fixed text, so it is safe to log and to return to the provider."""


def is_sensitive(text: str) -> bool:
    return SENSITIVE.search(text) is not None


def _stem(word: str) -> str:
    if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        word = word[:-1]
    for suffix in ("ing", "ed", "ly", "e"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            word = word.removesuffix(suffix)
            break
    if len(word) > 3 and word[-1] == word[-2] and word[-1] not in "aeiouls":
        word = word[:-1]
    return word[:-1] + "i" if word.endswith("y") else word


def _words(text: str) -> Iterable[str]:
    for match in WORD.finditer(text):
        word = match.group().casefold().replace("’", "'")
        yield "not" if word.endswith("n't") else word.split("'")[0]


def _plain(text: str) -> str:
    return f" {' '.join(_words(text))} "


def _quoted_statements(reason: str, sources: Sequence[str]) -> list[str]:
    quote = _plain(reason)
    return [
        statement
        for source in sources
        for statement in SENTENCE_END.split(source)
        if quote.strip() and quote in _plain(statement)
    ]


def grounded_text(
    reply: ReminderContextReply, sources: Sequence[str], *, step: str = ""
) -> str | None:
    """Return the sentence to show, or None when the model had nothing to add.

    `step` is the current saved action. Every other detail needs a verbatim quote from one source,
    because older sources can still describe a step the person has since edited.
    """
    text = " ".join((reply.text or "").split())
    if not text:
        return None
    for pattern, problem in (
        (MARKUP, "Use plain words without links or markup."),
        (SENSITIVE, "Leave out medical and crisis details."),
        (SCHEDULE, "Leave out days, dates, times and how often. The app shows the schedule."),
        (DIRECTIVE, "Invite the person. Do not tell them what they should do."),
        (FIRST_PERSON, "Speak to the person as you."),
    ):
        if pattern.search(text):
            raise UngroundedReminderError(problem)

    reason = (reply.reason or "").strip()
    statements = _quoted_statements(reason, sources) if reason else []
    if reason and not statements:
        raise UngroundedReminderError("Copy reason word for word from one source, or use null.")
    if not reason and PURPOSE.search(text):
        raise UngroundedReminderError("Give no reason unless a source states one.")

    known = {_stem(word) for word in (*_words(step), *_words(reason))}
    amounts = set(_words(step or reason))
    for word in _words(text):
        if word in AMOUNTS or any(character.isdigit() for character in word):
            allowed = word in amounts
        else:
            allowed = word in INVITATION or _stem(word) in known
        if not allowed:
            raise UngroundedReminderError(
                "Use only words from the step and the quoted reason for any detail."
            )

    if not NEGATION.search(text) and any(NEGATION.search(item) for item in (step, *statements)):
        raise UngroundedReminderError("Keep what the person chose not to do.")
    return text
