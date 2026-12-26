"""What a person's own words settle, and the few sentences Wave may say back to them.

The planner reads meaning. This only holds the few plain cases where a wrong reading would save
something, offer something again after a no, or put words in Moodi's mouth. Anything that is not
plain is left to the planner, and every save still needs a yes to its draft.
"""

import re

PLAIN = str.maketrans("’‘", "''")
_KEEP = r"(?:log|save|note|record|store|keep)"
_IT = (
    r"(?: (?:it|that|this|them|either|both|anything|everything|any of (?:it|this|that)|"
    r"(?:my |the )?(?:mood|note|check-?in|draft|report)))"
)
_REFUSAL = re.compile(
    rf"(?:(?:please )?(?:do not|don't|never) {_KEEP}{_IT}?|"
    rf"i (?:do not|don't|didn't) (?:really )?(?:want|need)(?: you)? to {_KEEP}{_IT}?|"
    rf"i(?:'d| would) rather not {_KEEP}{_IT}?|"
    rf"(?:there's )?no need to {_KEEP}{_IT}?|leave (?:it|this|that) (?:unlogged|unsaved)|"
    r"skip logging|(?:i'm |i was |it was )?just sharing)(?: please)?",
    re.IGNORECASE,
)
_POLITE = re.compile(
    r"(?:no|nope|ok|okay|actually|sorry|please|thanks|thank you|no thanks)?", re.IGNORECASE
)
_EVERYTHING = re.compile(r"\b(?:anything|everything|both|either|any of)\b", re.IGNORECASE)
_SHARING = re.compile(
    r"\bjust (?:sharing|venting)\b|\b(?:just|only) (?:want|wanted|need|needed) to "
    r"(?:vent\b|tell (?:someone|somebody|anyone|you)\b|"
    r"talk (?:about\b|to (?:someone|somebody|you)\b)|"
    r"get (?:it|this|that) (?:out|off)\b|"
    r"share(?: (?:it|this|that))?(?: with you\b|\s*(?:[.,;!]|$)))",
    re.IGNORECASE,
)
_NEGATED = re.compile(r"\b(?:not|never|no need|without|\w+n't)\b", re.IGNORECASE)
_ASK_TO_LOG = re.compile(
    r"(?:^|\b(?:please|then|also|now|to|you|let's)\s+)"
    r"(?:log|record|save|track|write down|put down)\b"
    r"(?=.*\b(?:mood|feel\w*|check-?in|it|this|that|today)\b)",
    re.IGNORECASE,
)
_POLITE_ASK = re.compile(r"(?:please |and )?(?:can|could|would|will) you\b", re.IGNORECASE)
_LEAD = r"^(?:(?:ok|okay|yes|well|so|just|then|now|also|actually|please)\s+)*"
_ASKING = r"\b(?:please|let's|(?:can|could|would|will) you|you to)\s+(?:just |now |still |please )?"
_WISH = r"\b(?:want|like|love|need)(?: you)? to\s+(?:just |still )?"
_LOG = r"(?:log(?! (?:in|out|on|off)\b)|record|track|write down)\b"
# A request to log one thing, and which. “I want to save my marriage” is not one.
_LOG_WHAT = re.compile(
    rf"(?:(?:{_LEAD}|{_ASKING})(?:{_LOG}|(?:save|put down)\b)|"
    rf"{_WISH}(?:{_LOG}|(?:save|put down)(?= (?:it|this|that|them)\b)))(?P<what>.*)",
    re.IGNORECASE,
)
_THAT_ONE = re.compile(
    r"\s*(?:(?:it|this|that|them)\b|(?:the|this|that|my) (?:report|draft)\b)?"
    r"(?:\s*(?:after all|anyway|instead|now|then|please|for me|as it was|too|this time))*[\s?]*",
    re.IGNORECASE,
)
# A request for anything else Moodi does. Someone who only shares can still ask for something.
_ASK_FOR = re.compile(
    rf"(?:{_LEAD}|{_ASKING})(?:open|show|list|find|start|change|move|update|edit|delete|remove|"
    r"cancel|make|add|help|remind|remember|note|keep)\b(?!-|\s+(?:is|was|has|went)\b)|"
    r"\breminders?\b",
    re.IGNORECASE,
)
_CHANGED_MIND = re.compile(r"i(?:'ve| have)? changed my mind", re.IGNORECASE)
_AMOUNT = re.compile(
    r"\d|\b(?:min(?:ute)?s?|hours?|half|zero|one|two|three|four|five|six|seven|eight|nine|ten)\b",
    re.IGNORECASE,
)
# Words that make no difference when someone says the same thing again.
_FILLER = frozenset(
    re.findall(
        r"\w+",
        "a again actually also an and but hey hi just my oh ok okay please so that the then this "
        "um well yes",
    )
)
# This one answers without the planner, so it allows no word that could say anything else. “I can't
# say I want to live” has to be read, not taken for a refusal.
_SMALL = (
    r"(?: (?:to|give|put|pick|use|do|a|an|any|the|it|that|this|my|mood|day|on|for|with|as|right|"
    r"now|today|please|thanks))*"
)
_NO_RATING = re.compile(
    r"(?:no[, ]+)?(?:i(?:'d| would) (?:rather|prefer) not|i (?:do not|don't) (?:want|like)|"
    rf"i (?:can't|cannot|won't)|no){_SMALL} "
    rf"(?:numbers?|rate|ratings?|scores?|scale|answer|say){_SMALL}[\s.!]*",
    re.IGNORECASE,
)
_NOTHING = re.compile(
    r"(?:skip(?: (?:it|that|this))?|no(?: thanks| thank you)?|nope|pass|"
    r"i(?:'d| would) rather not)[\s.!]*",
    re.IGNORECASE,
)
_WRONG_ACTION = re.compile(
    r"\bi (?:meant|mean (?:the|my|that|it was the))\b|"
    r"\b(?:the )?other one\b|\bwrong (?:one|action)\b|"
    r"^(?:(?:no|sorry|wait|actually)[\s,.]+)*not (?:the|my|that)\b",
    re.IGNORECASE,
)
_AS_WELL = re.compile(r"\b(?:also|too|as well)\b", re.IGNORECASE)
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)"
)
_DAY = re.compile(
    r"\b(?:today|tonight|yesterday|tomorrow|this (?:morning|afternoon|evening)|last (?:night|week)|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)day|(?:\w+ )?days? ago|the day before|"
    rf"\d{{1,2}}(?:st|nd|rd|th)|{_MONTH} \d{{1,2}}|\d{{1,2}} {_MONTH}|"
    r"\d{1,2}[/.]\d{1,2}[/.]\d{2,4}|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
# Everything Wave says back when someone tells it something. The planner picks a sentence by writing
# it, and the app shows its own copy. No other sentence of the planner's is shown there, so nothing
# has to be recognised as blame, advice or a guess.
NEUTRAL = (
    "Thanks for telling me.",
    "Thanks for sharing.",
    "I’m glad you told me.",
    "I hear you.",
)
# These say that it was hard, so the person has to say so first. No sentence here approves of
# anything: “I feel great since I stopped my pills” must never be met with gladness.
SORRY = (
    "That sounds hard.",
    "That sounds like a lot.",
    "I’m sorry that happened.",
    "I’m sorry to hear that.",
)
GREETING = ("Hello.", "Hi.", "Hi there.", "Take your time.", "I’m here to listen.")
# After a request these would sound as if it was done, so they only answer a thank-you.
WELCOME = ("You’re welcome.", "Glad to help.", "Any time.")
_THANKS = re.compile(r"\b(?:thanks|thank you|thx|cheers|appreciate)\b", re.IGNORECASE)
# A word missing here only makes a reply plainer. It never lets another sentence through.
_HEAVY = re.compile(
    r"\b(?:rough|awful|terrible|horrible|bad|badly|worse|worst|sad|upset|hurt|cried|crying|lonely|"
    r"tired|exhausted|drained|anxious|worried|scared|afraid|nervous|stressed|stressful|"
    r"overwhelmed|overwhelming|angry|frustrated|frustrating|ashamed|guilty|hopeless|struggling|"
    r"struggled|difficult|painful|died|death|hospital|fight|fought|argued|argument|"
    r"(?:is|was|been|felt|feels|really|too|very|so|a) hard|(?:feel|feeling|felt) (?:\w+ )?low)\b",
    re.IGNORECASE,
)
_BRIGHT = re.compile(
    r"\b(?:proud|happy|glad|great|good|better|best|relieved|calm|calmer|excited|grateful|thankful|"
    r"enjoyed|fun|lovely|wonderful|nice|loved|lighter)\b",
    re.IGNORECASE,
)
_HELD_BACK = re.compile(
    r"\b(?:no|not|never|nothing|without|hardly|barely|less|if|\w+n't)\b", re.IGNORECASE
)

# Any talk of something having been written, true or not. The app says that itself, from what is
# stored. “You saved a note about it” is about the person and is left alone.
_WRITTEN = (
    r"(?:saved|logged|recorded|noted|kept|stored|added|updated|marked|scheduled|submitted|sent)"
)
_CLAIM = re.compile(
    rf"(?<!\byou )(?<!\byou've )(?<!\byou have )\b{_WRITTEN}\b|"
    r"\b(?:in|to|on) (?:your|the) (?:journal|journey|notes?|diary|records?|plan|history|log)\b|"
    r"\ball (?:set|done)\b|(?:'s|\bis|\bare|\bbeen|\bi|\bi've) (?:now |already )?(?:set|done)\b|"
    r"^(?:(?:yes|yep|ok|okay)[\s,.!]+)?done\b",
    re.IGNORECASE,
)
_THING = (
    r"(?:it|this|that|them|both|all|anything|everything|mood|note|check-?in|report|draft|reminder)"
)
_WRITE = r"(?:saved?|log(?:ged)?(?! (?:in|out|on|off)\b)|record(?:ed)?|noted|stored?|kept)"
_ASKS_IF_SAVED = re.compile(
    rf"\b{_THING}\b.*\b{_WRITE}\b|\b{_WRITE}\b.*\b{_THING}\b|"
    rf"\b(?:did|is|was|has) {_THING}\b.*\b(?:through|sent|in (?:there|my (?:journal|journey)))\b",
    re.IGNORECASE,
)
# How a question starts when it is typed without its mark. “Did my walk” and “did it today” are
# reports. A question this misses gets a plainer reply, never the planner's answer.
_DID_IT = (
    r"did (?:it|this|that|them|those)(?:$| (?:this|today|yesterday|already|again|anyway|earlier|"
    r"once|twice|on|at|in|with|for|before|after|last)\b)"
)
_SOMEONE = (
    r"(?:i|you|he|she|it|we|they|this|that|these|those|there|any\w*|some\w*|every\w*|"
    r"(?:my|his|her|their|our|the) \w+(?= \w))"
)
_VERB = r"(?:is|are|am|was|were|do|does|did|can|could|should|would|will|has|have|had)(?:n't| not)?"
_ASKS = re.compile(
    rf"(?:(?:so|well|wait|hey|ok|okay|also|then|or)\s+)*(?:(?:what|how) (?:about|if|come)|"
    rf"(?:who|why|when|where)(?:'s| {_VERB})|"
    rf"(?:what|how|which)(?:'s| (?:(?!(?:i|you|he|she|it|we|they|a|an|happened)\b)\w+ )?{_VERB})|"
    rf"(?!{_DID_IT}){_VERB} {_SOMEONE}|(?:is|are) \w+ \w+)\b",
    re.IGNORECASE,
)


def _plain(text: str) -> str:
    return " ".join(text.translate(PLAIN).split())


def _clauses(message: str) -> list[str]:
    """The parts of a message, each with the question mark that closes it."""
    parts = re.split(r"[,.;!–—]+\s*|(?<=\?)\s*|\b(?:and|but|so)\b", _plain(message))
    return [part.strip() for part in parts if part and part.strip()]


def refuses(message: str) -> bool:
    """The whole message says not to keep something. “Don't save the part about…” is a change."""
    parts = [part for part in _clauses(message) if not _POLITE.fullmatch(part)]
    return bool(parts) and all(_REFUSAL.fullmatch(part) for part in parts)


def refuses_everything(message: str) -> bool:
    return refuses(message) and _EVERYTHING.search(message) is not None


def just_sharing(message: str) -> bool:
    """They want to tell someone, not to keep a record of it."""
    if asks_to_log(message):
        return False
    said = _SHARING.search(_plain(message)) is not None
    return said or any(_REFUSAL.fullmatch(part) for part in _clauses(message))


def only_sharing(said: list[str]) -> bool:
    """They said that they only want to tell someone, and have not asked to log anything since."""
    for message in reversed(said):
        if asked_to_log(message) is not None:
            return False
        # “Don't save it” by itself is about one draft.
        if _SHARING.search(_plain(message)) or (just_sharing(message) and not refuses(message)):
            return True
    return False


def _requests(message: str) -> list[str]:
    """The parts that may ask for something: not a no, and a question only if it is a polite one."""
    return [
        clause
        for clause in _clauses(message)
        if not _NEGATED.search(clause)
        and (not clause.endswith("?") or _POLITE_ASK.match(clause) is not None)
    ]


def asks_to_log(message: str) -> bool:
    """A plain request to log this. A question about logging, or a no, is not one."""
    return any(_ASK_TO_LOG.search(clause) for clause in _requests(message))


def asked_to_log(message: str) -> str | None:
    """What a request to log something names, in their words. It is empty for “log it after all”."""
    for clause in _requests(message):
        if found := _LOG_WHAT.search(clause):
            return "" if _THAT_ONE.fullmatch(found["what"]) else found["what"].strip()
    return None


def only_asks_to_log(message: str) -> bool:
    """The request is all there is, so nothing in it changes what would be logged."""
    return asked_to_log(message) is not None and all(
        asked_to_log(part) is not None or _POLITE.fullmatch(part) or _CHANGED_MIND.fullmatch(part)
        for part in _clauses(message)
    )


def asks_for_something(message: str) -> bool:
    """A request for something Moodi does, so not only something they tell."""
    return asked_to_log(message) is not None or any(
        _ASK_FOR.search(clause) for clause in _requests(message)
    )


def _spoken(text: str) -> list[str]:
    words = re.findall(r"\w+(?:'\w+)?", _plain(text).casefold())
    return [word for word in words if word not in _FILLER]


def says_again(message: str, earlier: str) -> bool:
    """Everything in it was already said in that earlier message, in the same words.

    Another number, a “didn't” or any new word makes it something else. The planner reads that.
    """
    parts, known = (
        [words for part in re.split(r"[.!?;\n]+", text) if (words := _spoken(part))]
        for text in (message, earlier)
    )
    same = _spoken(message) == _spoken(earlier)
    return bool(parts) and (same or all(part in known for part in parts))


def has_amount(message: str) -> bool:
    return _AMOUNT.search(message) is not None


def will_not_rate(message: str) -> bool:
    text = _plain(message)
    return bool(_NOTHING.fullmatch(text) or _NO_RATING.fullmatch(text))


def corrects_action(message: str) -> bool:
    """They meant another action, so the first one was a mistake and not a second report."""
    text = _plain(message)
    return bool(_WRONG_ACTION.search(text)) and not _AS_WELL.search(text)


def names_a_day(message: str) -> bool:
    return _DAY.search(message) is not None


def is_question(message: str) -> bool:
    return message.rstrip().endswith("?")


def _asks(clause: str) -> bool:
    return clause.endswith("?") or _ASKS.match(clause) is not None


def asks(message: str) -> bool:
    """They ask something, with or without a question mark. This only ever picks a wording."""
    return any(_asks(clause) for clause in _clauses(message))


def claims_a_write(text: str) -> bool:
    return _CLAIM.search(_plain(text)) is not None


def asks_if_saved(message: str) -> bool:
    """A question about whether something was kept. What is stored answers it, not the planner."""
    return asks(message) and _ASKS_IF_SAVED.search(_plain(message)) is not None


def _key(sentence: str) -> str:
    return _plain(sentence).rstrip(" .!").casefold()


def _says_it_was_hard(message: str) -> bool:
    """They say it plainly: not asked, denied or supposed, and not beside something good."""
    text = _plain(message)
    parts = re.split(r"[,.;!–—]+|(?<=\?)|\b(?:and|but)\b", text)
    return not _BRIGHT.search(text) and any(
        _HEAVY.search(part) and not _HELD_BACK.search(part) and not _asks(part.strip())
        for part in parts
    )


def acknowledgment(text: str | None, said: list[str], *, small_talk: bool = False) -> str | None:
    """The app's copy of the one or two sentences the planner picked, or None for anything else."""
    message = said[-1] if said else ""
    allowed = [*NEUTRAL]
    if small_talk:
        allowed += [*GREETING, *(WELCOME if _THANKS.search(message) else ())]
    if _says_it_was_hard(message):
        allowed += SORRY
    known = {_key(sentence): sentence for sentence in allowed}
    picked = [known.get(_key(part)) for part in re.split(r"(?<=[.!])\s+", (text or "").strip())]
    return " ".join(picked) if len(picked) <= 2 and all(picked) else None
