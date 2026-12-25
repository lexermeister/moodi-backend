"""Turn the person's own stated reason into one reminder sentence, or refuse.

The model only points at words in a source. The sentence is written here around that exact quote,
so the model cannot reword, reorder or reverse it. These are English pattern checks, not proof of
meaning. They cannot tell whether a quoted reason belongs to this step. They also miss a name in
lower case and any sensitive phrase outside the list. A refused quote leaves neutral wording.
"""

import re
from collections.abc import Sequence

from app.schemas.reminder_context import ReminderContextReply

MAX_SENTENCE_LENGTH = 160
WORD = re.compile(r"[^\W_]+(?:'[^\W_]+)*")
SENTENCE_END = re.compile(r"[.!;\n]+")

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

# Negation, contrast, doubt, aversion and questions can turn a short quote into its opposite.
# "He" and "she" lose the person they refer to.
UNCLEAR = re.compile(
    r"\b(?:no|not|never|none|nobody|nothing|neither|nor|cannot|without|against|unless|except"
    r"|instead|rather|less|fewer|hardly|barely|rarely|only|but|although|though|however|if"
    r"|maybe|perhaps|might|possibly|unsure|avoid\w*|stop\w*|quit\w*|skip\w*|prevent\w*"
    r"|reduc\w*|worr\w*|afraid|fear\w*|dread\w*|hat(?:e|es|ed|ing)|dislik\w*|refus\w*"
    r"|(?:tired|sick) of|he|him|his|she|her|hers"
    r"|(?:used|tends?|tended|seem\w*|start\w*|beg[aiu]n\w*|forg[eo]t\w*|fail\w*|struggl\w*"
    r"|about|hard|difficult|me|us|them) to)\b"
    r"|n't\b|\?",
    re.I,
)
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

UNSUITABLE = (
    (re.compile(r"https?:|www\.|[{}<>\[\]|*#@\\`]", re.I), "Use plain words without markup."),
    # The saved schedule owns every day, time and repeat. The person can change it after agreeing.
    (
        re.compile(
            r"\b(?:today|tonight|yesterday|tomorrow|noon|midnight|daily|weekly|monthly"
            r"|week(?:day|end)s?|(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
            r"|january|february|april|june|july|august|september|october|november|december"
            r"|(?:every|each|last|next|this)"
            r"\s+(?:day|night|morning|afternoon|evening|week|month|year)s?"
            r"|(?:once|twice|times)\s+(?:a|an|per|each|every)\s+\w+"
            r"|\d{1,2}[:.]\d{2}|\d{1,2}\s*[ap]\.?m|\d{1,2}(?:st|nd|rd|th)"
            r"|(?:march|may)\s+\d{1,2}|\d{1,2}\s+(?:march|may))\b"
            r"|\bo'clock\b",
            re.I,
        ),
        "Leave out days, dates, times and how often. The app shows the schedule.",
    ),
    (
        re.compile(r"\b(?:should|must|(?:need|have|ought) to|make sure|don't forget)\b", re.I),
        "Choose a reason that does not pressure the person.",
    ),
    (re.compile(r"\b(?:I|you)(?:'ll| will)\b", re.I), "Copy the reason, not the commitment."),
    (re.compile(r"\b(?:we|us|our|ours)\b", re.I), "Choose a reason about the person alone."),
)
AMOUNTS = frozenset(
    WORD.findall(
        "one two three four five six seven eight nine ten eleven twelve half couple few several "
        "once twice hour hours"
    )
)

FIRST_PERSON = re.compile(r"\b(?:I am|I was|I'm|I|me|my|mine|myself)\b", re.I)
SECOND_PERSON = {
    "i am": "you are",
    "i was": "you were",
    "i'm": "you're",
    "i": "you",
    "me": "you",
    "my": "your",
    "mine": "yours",
    "myself": "yourself",
}


class UngroundedReminderError(ValueError):
    """The message is fixed text, so it is safe to log and to return to the provider."""


def is_sensitive(text: str) -> bool:
    return SENSITIVE.search(text) is not None


def is_usable(source: str) -> bool:
    """Whether a source is plain enough to quote in part. Others are not sent for wording."""
    text = source.replace("’", "'")
    # With both "I" and "you", it is unclear which one is the person.
    mixed = SELF.search(text) and OTHER.search(text)
    return not (is_sensitive(text) or UNCLEAR.search(text) or mixed)


def grounded_text(
    reply: ReminderContextReply, sources: Sequence[str], *, step: str = ""
) -> str | None:
    """Return the sentence to show, or None when the model found no reason.

    `step` is the current saved action. Without one, the reminder is for a session and the reason
    is a topic the person wants to bring.
    """
    reason = _tidy(reply.reason or "").rstrip(" .!;")
    if not reason:
        return None
    quote = _quoted(reason, sources, whole=not step)
    if quote is None or not (REASON if step else TOPIC).match(quote):
        raise UngroundedReminderError(
            "Copy one stated reason, or one whole topic, word for word through to the end of its "
            "sentence. Use null when there is none."
        )
    for pattern, problem in UNSUITABLE:
        if pattern.search(quote):
            raise UngroundedReminderError(problem)

    words = WORD.findall(quote)
    if any(word != word.lower() and word.split("'")[0] != "I" for word in words[1:]):
        raise UngroundedReminderError("Choose a reason that names nobody, or use null.")
    # A reason can outlive an edit to the step, so it may not bring an old amount back.
    current = set(WORD.findall(step.lower()))
    amounts = {word for word in map(str.lower, words) if word in AMOUNTS or re.search(r"\d", word)}
    if step and amounts - current:
        raise UngroundedReminderError("Choose a reason without an amount, or use null.")

    quote = FIRST_PERSON.sub(lambda match: SECOND_PERSON[match.group().lower()], quote)
    quote = quote[0].lower() + quote[1:]
    text = (
        f"You chose this {quote}. Ready to take that step?"
        if step
        else f"You wanted to talk about {quote}."
    )
    if len(text) > MAX_SENTENCE_LENGTH:
        raise UngroundedReminderError("Choose a shorter reason, or use null.")
    return text


def _tidy(text: str) -> str:
    return " ".join(text.replace("’", "'").split())


def _quoted(reason: str, sources: Sequence[str], *, whole: bool) -> str | None:
    """The source's own copy of the reason. It has to run to the end of its sentence."""
    for source in filter(is_usable, sources):
        for statement in map(_tidy, SENTENCE_END.split(source)):
            before, quote = statement[: -len(reason)], statement[-len(reason) :]
            if quote.lower() != reason.lower():
                continue
            if not before or (
                not whole and before.endswith(" ") and not EARLIER_REASON.search(before)
            ):
                return quote
    return None
