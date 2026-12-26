"""What a person's own words settle, and which of the planner's words may be shown.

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
    r"get (?:it|this|that) (?:out|off)\b|share(?: (?:it|this|that))?(?: with you\b|[\s.,;!]*$))",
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
# Text that says something was written. “I haven't saved anything” and “not saved yet” do not.
_WRITTEN = r"(?:saved|logged|recorded|noted|kept|stored|added|updated|marked|scheduled|set)"
_CLAIM = re.compile(
    rf"\bi(?:'ve| have)? (?:just |already |now )?{_WRITTEN}\b|"
    rf"\b(?:it|that|this|everything|check-?in|mood|note|report|reminder|to-?do|draft)"
    rf"(?:'s| is| has been| was)(?: now| all| already)? {_WRITTEN}\b|^(?:all )?{_WRITTEN}\b",
    re.IGNORECASE,
)

# The planner may write one short, warm sentence about what they just said. It may not say what
# Moodi did or will do, advise, explain, name a condition, promise anything or ask.
_OWN_CLAIMS = re.compile(
    r"\b(?:i(?!'m (?:so |really |very )?(?:sorry|glad|happy)\b| hear\b)(?:'\w+)?|we(?:'\w+)?|us)\b",
    re.IGNORECASE,
)
_NOT_ACKNOWLEDGING = re.compile(
    r"[?\n\d]|\b(?:sav(?:e|ed|ing)|log|logged|logging|not(?:e|ed|es|ing)|record\w*|stored?|added|"
    r"sent|told|shared|remind\w*|alert\w*|schedul\w*|"
    r"should|must|need to|have to|had better|(?:may|might|could|would) help|recommend\w*|"
    r"suggest\w*|therap\w*|diagnos\w*|symptom\w*|disorder\w*|medicat\w*|pills?|dos(?:e|es|age)|"
    r"because|means?|that's why|clearly|obviously|"
    r"you(?:'re| are| were| seem\w*| sound\w*| look\w*| feel| felt|'ll| will| can| could)|"
    r"will|always|never|any ?time|here for you|here to|rely|lean on|promise\w*)\b|"
    r"(?:^|[.!;,]\s+|\bplease )"
    r"(?:try|stop|start|take|avoid|consider|go|keep|let|talk|ask|call|do)\b",
    re.IGNORECASE,
)
SHORT = 160
# Words for a condition may only come back to someone who used them.
_CONDITIONS = re.compile(
    r"\b(depress|anxi|panic|trauma|burn ?out|burnt|bipolar|ptsd|adhd|ocd|addict|mani[ac]|psycho|"
    r"insomnia|phobi|suicid|dissociat|paranoi)\w*",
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


def asks_to_log(message: str) -> bool:
    """A plain request to log this. A question about logging, or a no, is not one."""
    for clause in _clauses(message):
        if _NEGATED.search(clause) or (clause.endswith("?") and not _POLITE_ASK.match(clause)):
            continue
        if _ASK_TO_LOG.search(clause):
            return True
    return False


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


def claims_a_write(text: str) -> bool:
    return _CLAIM.search(_plain(text)) is not None


def acknowledgment(text: str | None, said: list[str]) -> str | None:
    """The planner's sentence, if it does nothing but respond to what the person said."""
    text = (text or "").strip()
    plain = text.translate(PLAIN)
    if (
        not text
        or len(text) > SHORT
        or _NOT_ACKNOWLEDGING.search(plain)
        or _OWN_CLAIMS.search(plain)
    ):
        return None
    theirs = " ".join(said).translate(PLAIN).casefold()
    if any(match[1].casefold() not in theirs for match in _CONDITIONS.finditer(plain)):
        return None
    # A name they never mentioned came from somewhere else.
    names = re.findall(r"(?<![.!]\s)(?<!^)\b[A-Z]\w+", plain)
    return None if any(name.casefold() not in theirs for name in names) else text
