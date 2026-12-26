"""Read a plain question about the past into words, dates and kinds of record, without a model.

This only has to catch the clear questions, so their records can go with the first request. The
planner can still search for anything it misses.
"""

import re
from calendar import monthrange
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

from app.schemas.session_insights import WEEKDAYS
from app.schemas.wave import WaveMemoryKind, WaveMemorySearch

ASKING = r"(?:what|when|where|who|which|how|why)"
OWN = r"(?:i|we|my|our|me)"
HELPER = r"(?:did|was|were|have|has|had)"
HAPPENED = rf"(?:{HELPER}|\w+ed|said|told|wrote|spoke|went|felt)"
LEAD = r"(?:(?:hey|hi|hello|ok|okay|so|and|but|also|well|wave|actually|sorry|please)\b[, ]*)*"
QUESTION = re.compile(
    LEAD
    + "(?:"
    + "|".join(
        (
            # “What did I say” and “what did Omar tell me”, but not “when I was little”.
            rf"{ASKING}(?! {OWN}\b)(?: \w+){{0,3}}? {HELPER}(?: \w+){{0,3}}? {OWN}\b",
            rf"{HELPER} {OWN}\b",
            r"what happened\b",
            r"(?:what )?do you (?:still )?(?:remember|recall)\b",
            rf"(?:(?:can|could|would) you (?:please )?)?(?:remind|tell|show) me (?:again )?"
            rf"(?:{ASKING}|if|whether)\b.*\b{OWN}\b.*\b{HAPPENED}\b",
            rf"do you know (?:{ASKING}|if|whether)\b.*\b{OWN}\b.*\b{HAPPENED}\b",
        )
    )
    + ")"
)
# These ask for what was said or recorded, so only a record can answer them. “Was I too harsh?”
# also looks back, but it wants a person's answer.
RECORDED = re.compile(
    rf"{HELPER}(?: \w+){{0,3}}? (?:say|said|tell|told|write|written|mention\w*|discuss\w*|"
    r"talk\w*|agree\w*|decide\w*|log\w*|note\w*|record\w*|rate\w*|ever|already|last)\b"
    r"|\b(?:remember|recall|remind me)\b"
    rf"|\bwhen {HELPER}\b|\bhow was my (?:mood|energy|sleep|motivation)\b"
)
UPCOMING = re.compile(
    LEAD
    + r"(?:when(?: is|'?s) (?:my|our)(?: next)?(?: therapy)? (?:session|appointment|visit)\b"
    + r"|when (?:do|will) (?:i|we) (?:next )?(?:see|meet|speak)\b"
    + r"|(?:when|what|do|is|have)\b(?!.*\bshould\b).*\b(?:coming up|upcoming)\b)"
)
# Short messages that only make sense after an answer from the records.
PLEASE = r"(?: please)?[ .!?]*"
CAN_YOU = r"(?:(?:can|could|would|will) you (?:please )?)?"
THAT = r"(?:that|this|it|those|these|them|him|her)"
# Said before a follow-up, and no part of it.
THANKS = re.compile(
    r"^(?:(?:thanks|thank you|great|good|nice|cool|oh|right|hmm?|got it)\b[,.! ]*)+"
)
SAYING = r"(?:say|write|tell you|mention|note|log|save|record|talk|discuss|agree)"
MORE = re.compile(
    LEAD
    + "(?:"
    + "|".join(
        (
            r"(?:what|anything|something) (?:else|more)",
            r"(?:any|some) ?more",
            r"more",
            r"(?:is|was) there (?:(?:anything|something) (?:else|more)|(?:any )?more)",
            rf"(?:did|have) (?:i|we) {SAYING} (?:anything|something) (?:else|more)",
            rf"{CAN_YOU}(?:tell|show|give) me (?:some )?more",
        )
    )
    + rf")(?: did (?:i|we) {SAYING})?"
    + r"(?P<about> (?:about|on|with|from|in|on|since|before|after|during|last|this) (?!you)"
    + r"[^.!?]{1,60}?)?"
    + PLEASE
)
WHEN = r"(?:when|(?:what|which) (?:day|date|time|week|month))"
AGAIN = r"(?:again|one more time|once more)"
# What was shown, but not a person: “can you bring him back” is not about a record.
IT = r"(?:that|this|it|those|these)(?: (?:one|ones|notes?))?"
SHOWN = rf"(?:{IT}|them)"
SAME = re.compile(
    LEAD
    + "(?:"
    + "|".join(
        (
            rf"{WHEN}(?: exactly)? (?:was|were) {SHOWN}(?: from| on)?(?: {AGAIN})?",
            rf"{WHEN}(?: exactly)? did (?:{SHOWN} happen|(?:i|we) {SAYING} {SHOWN})(?: {AGAIN})?",
            rf"{CAN_YOU}(?:remind|tell) me {WHEN} {SHOWN} (?:was|were|happened)(?: {AGAIN})?",
            rf"(?:how )?long ago was {IT}",
            rf"was {IT} (?:from )?(?:today|yesterday|(?:this|last) (?:week|month|year|session))",
            rf"what (?:was|were) {SHOWN}(?: {AGAIN})?",
            rf"what did {IT} say(?: {AGAIN})?",
            rf"{CAN_YOU}(?:remind|tell) me what {IT} (?:was|said)(?: {AGAIN})?",
            rf"{CAN_YOU}(?:say|show|repeat|read)(?: me)? {SHOWN}(?: back)?(?: to me)?(?: {AGAIN})?",
            rf"{CAN_YOU}tell me {IT}(?: {AGAIN})?",
            rf"{CAN_YOU}(?:(?:say|show|read)(?: me)?|find {IT}) {AGAIN}",
            rf"{CAN_YOU}(?:bring|pull) {IT} (?:back(?: up)?|up)(?: {AGAIN})?",
            rf"(?:can|could|may) i (?:see|read|hear) {SHOWN}(?: {AGAIN})?",
            rf"what (?:exactly )?did (?:i|we) {SAYING}(?: about {THAT})?(?: exactly| {AGAIN})?",
            rf"how did i feel(?: about {THAT})?(?: then| that day| after(?:wards?)?)?",
            AGAIN,
        )
    )
    + ")"
    + PLEASE
)
# “What about work?” and “and my sister?”, but not a suggestion or the start of a story.
INSTEAD = re.compile(
    LEAD
    + r"(?:what about(?! (?:an?|you|just|if|when|we|i|\w+ing)\b)|"
    + r"(?=.*\?)(?:and|or)(?= (?:my|our|the|in|on|at|from|last|this|since|before|after|during)\b))"
    + r"(?P<about> [^.!?]{1,60}?)"
    + PLEASE
)
# “Can you bring back that thing that helped me sleep” asks for something and tells Wave nothing.
REQUEST = re.compile(
    LEAD + r"(?:(?:can|could|would|will) you|(?:show|tell|remind|give) me|find|search|"
    r"look (?:up|for)|(?:bring|pull) (?:back|up))\b"
)
# Reminders and what is still open already have their own current reads.
ELSEWHERE = re.compile(r"\b(?:reminders?|left|still (?:open|to)|pending|outstanding|remaining)\b")

NAMES: tuple[tuple[re.Pattern[str], tuple[WaveMemoryKind, ...]], ...] = (
    (re.compile(r"\b(?:notes?|journal|diary)\b"), ("note",)),
    (
        re.compile(
            r"\b(?:check.?ins?|ratings?|rated?|scores?)\b"
            r"|\bhow\b.*\b(?:mood|energy|sleep|slept|motivation)\b"
        ),
        ("check_in",),
    ),
    (re.compile(r"\bhow (?:did|have|was) i (?:feel|been|feeling|doing)\b"), ("check_in", "note")),
    (
        re.compile(
            r"\b(?:agreed?|therapist|counsell?or|psychologist|sessions?|appointment|homework)\b"
            r"|\bwe (?:\w+ )?(?:discuss|talk|decide|say|said|cover|plan|work|go over)"
        ),
        ("session", "action"),
    ),
    (re.compile(r"\b(?:plans?|actions?|to.?dos?|tasks?)\b"), ("action", "outcome")),
)
# Words that only ask, and words that name a kind of record. Neither says what it is about.
SKIP = frozenset(
    re.findall(
        r"\w+",
        """
    a about actually again ago all also am an and any anything are around as ask asked at be
    been before being between but by can could day days did do does doing done down each else
    ever every everything for from get give go goes going gone got had happen happened has have
    having he hello helped helps her hers hey hi him his how i if in into is it its just know
    last let like log logged long look made make many may me mean mention mentioned might mine
    more most much my need new no not now of off ok okay on once one or our out over please
    recall remember remind said save saved saw say saying see she should show since so some
    something speak spoke still such talk talked talking tell than that the their them then
    there these they thing things think this those thought time times to today told too until up
    us want was wave we week weeks well went were what when where whether which while who why
    will with would yes you your yours

    actions action agree agreed appointment check checkin checkins complete completed counsellor
    counselor decide decided diary discuss discussed feel feeling feelings felt finish finished
    homework ins journal note notes plan plans psychologist rate rated rating ratings score scores
    session sessions task tasks therapist therapy todo todos write writing written wrote
    """,
    )
)

MONTHS = re.findall(
    r"\w+",
    "january february march april may june july august september october november december",
)
COUNTS = {
    word: number
    for number, word in enumerate(
        re.findall(r"\w+", "one two three four five six seven eight nine ten eleven twelve"), 1
    )
} | {"a": 1, "couple": 2, "few": 3}
UNIT_DAYS = {"day": 1, "week": 7, "month": 30}

START = r"(?<!\w)(?:(since|after|before) )?"
AT = r"(?:(?:in|on|over|during|for|from|at) )?(?:the )?"
MONTH = r"(?P<month>" + "|".join(f"{name[:3]}(?:{name[3:]})?" for name in MONTHS) + r"|sept)"
YEAR = r"(?:,? (?P<year>\d{4})\b)?"
COUNT = r"(?:a (?=couple|few))?(?P<count>\d{1,2}|" + "|".join(COUNTS) + r")(?: of)?"
UNIT = r"(?P<unit>day|week|month)"

type Days = tuple[date, date]


def _month_days(year: int, month: int) -> Days:
    return date(year, month, 1), date(year, month, monthrange(year, month)[1])


def _month(match: re.Match[str]) -> int:
    return next(index for index, name in enumerate(MONTHS, 1) if name[:3] == match["month"][:3])


def _iso(match: re.Match[str], today: date) -> Days:
    day = date.fromisoformat(match["day"])
    return day, day


def _date(match: re.Match[str], today: date) -> Days:
    """Without a year, a question about the past means the latest one that has happened."""
    day = date(int(match["year"] or today.year), _month(match), int(match["day"]))
    if not match["year"] and day > today:
        day = day.replace(year=day.year - 1)
    return day, day


def _count(match: re.Match[str]) -> int:
    return COUNTS.get(match["count"]) or int(match["count"])


def _ago(match: re.Match[str], today: date) -> Days:
    count, size = _count(match), UNIT_DAYS[match["unit"]]
    if match["count"] in ("couple", "few"):
        # “A few weeks ago” is loose, so look on both sides of it.
        return today - timedelta(days=2 * size * count), today - timedelta(days=size)
    middle, slack = today - timedelta(days=size * count), timedelta(days=size // 2)
    return middle - slack, middle + slack


def _past(match: re.Match[str], today: date) -> Days:
    count = _count(match) if match["count"] else 1
    return today - timedelta(days=UNIT_DAYS[match["unit"]] * count), today


def _calendar(match: re.Match[str], today: date) -> Days:
    last = match["which"] == "last"
    if match["unit"] == "week":
        start = today - timedelta(days=today.weekday() + 7 * last)
        return start, start + timedelta(days=6)
    if match["unit"] == "month":
        day = today.replace(day=1) - timedelta(days=1) if last else today
        return _month_days(day.year, day.month)
    return date(today.year - last, 1, 1), date(today.year - last, 12, 31)


def _weekday(match: re.Match[str], today: date) -> Days:
    back = (today.weekday() - WEEKDAYS.index(match["weekday"]) - 1) % 7 + 1
    return today - timedelta(days=back), today - timedelta(days=back)


def _named_month(match: re.Match[str], today: date) -> Days:
    month = _month(match)
    return _month_days(int(match["year"] or today.year - (month > today.month)), month)


DATES: tuple[tuple[re.Pattern[str], Callable[[re.Match[str], date], Days]], ...] = tuple(
    (re.compile(START + AT + phrase), days)
    for phrase, days in (
        (r"(?P<day>\d{4}-\d\d-\d\d)\b", _iso),
        (MONTH + r" (?P<day>\d{1,2})(?:st|nd|rd|th)?\b" + YEAR, _date),
        (r"(?P<day>\d{1,2})(?:st|nd|rd|th)?(?: of)? " + MONTH + r"\b" + YEAR, _date),
        (COUNT + " " + UNIT + r"s? ago\b", _ago),
        (r"(?:past|last) " + COUNT + " " + UNIT + r"s?\b", _past),
        (r"past (?P<count>)" + UNIT + r"\b", _past),
        (r"(?P<which>this|last) (?P<unit>week|month|year)\b", _calendar),
        (r"(?:last )?(?P<weekday>" + "|".join(WEEKDAYS) + r")\b", _weekday),
        (r"(?:yesterday|last night)\b", lambda _, today: (today - timedelta(days=1),) * 2),
        (r"(?:today|tonight|this (?:morning|afternoon|evening))\b", lambda _, today: (today,) * 2),
        (r"(?:lately|recently)\b", lambda _, today: (today - timedelta(days=14), today)),
    )
) + (
    # “May” and “march” are also ordinary words, so a month on its own needs a word before it.
    (re.compile(START + r"(?:in|during|last|this|from|of) " + MONTH + r"\b" + YEAR), _named_month),
    (re.compile(r"(?<!\w)(since|after|before) " + MONTH + r"\b" + YEAR), _named_month),
)
LAST_SESSION = re.compile(
    START + r"(?:(?:in|at|during|from) )?(?:(?:my|our|the) )?"
    r"(?:last|latest|previous|most recent) (?:therapy )?(?:session|appointment|visit)\b"
)


@dataclass(frozen=True)
class FollowUp:
    """What the next message asks about the records an answer has just shown."""

    search: WaveMemorySearch
    # Only what has not been shown yet.
    more: bool = False
    # The records that were shown, as they are now.
    same: bool = False
    # Only fixed words and dates, so there is nothing else in it for a model to read.
    fixed: bool = False


class _Dates:
    """The dates a question names, taken out of its text so they are not searched as words."""

    def __init__(self, today: date):
        self.today = today
        self.since: list[date | None] = []
        self.until: list[date] = []

    def add(self, match: re.Match[str], days: Days) -> str:
        first, last = days
        if match[1] == "before":
            self.since.append(None)
            self.until.append(first - timedelta(days=1))
        else:
            self.since.append(first)
            self.until.append(self.today if match[1] else min(last, max(first, self.today)))
        return " "

    def take(self, text: str) -> str:
        for pattern, days in DATES:

            def replace(match: re.Match[str], days=days) -> str:
                try:
                    return self.add(match, days(match, self.today))
                except ValueError:
                    return match[0]  # There is no 31 November.

            text = pattern.sub(replace, text)
        return text

    def span(self) -> tuple[date | None, date | None]:
        first = None if None in self.since else min(filter(None, self.since), default=None)
        return first, max(self.until, default=None)


def search_words(text: str) -> list[str]:
    """The words that say what this is about, without “didn't” or the end of “sister's”."""
    text = re.sub(r"\w+n't\b|'\w+", " ", text.casefold().replace("’", "'"))
    return list(dict.fromkeys(word for word in re.findall(r"[^\W_]+", text) if word not in SKIP))


def subject(message: str, today: date) -> list[str]:
    """The words someone used for what a message is about, without its dates."""
    text = " ".join(message.casefold().replace("’", "'").split())
    return search_words(_Dates(today).take(LAST_SESSION.sub(" ", text)))


def _find(message: str, *patterns: re.Pattern[str]) -> str | None:
    """The first sentence that asks one of these."""
    text = " ".join(message.casefold().replace("’", "'").split())
    parts = re.split(r"(?<=[.!?;]) ", text)
    return next((part for part in parts if any(p.match(part) for p in patterns)), None)


def needs_record(message: str) -> bool:
    """Whether only a saved record can answer this, so model text must not."""
    asked = _find(message, QUESTION)
    return bool(_find(message, UPCOMING) or (asked and RECORDED.search(asked)))


def statements(message: str) -> str:
    """What a message says, without the sentences that only ask Wave for something."""
    text = " ".join(message.casefold().replace("’", "'").split())
    parts = re.split(r"(?<=[.!?;]) ", text)
    return " ".join(
        part
        for part in parts
        if not (part.endswith("?") or REQUEST.match(part) or needs_record(part))
    )


def _read(text: str, today: date, last_session: Callable[[], date | None]) -> WaveMemorySearch:
    """The words, dates and kinds of record that a text names."""
    dates = _Dates(today)
    kinds: list[WaveMemoryKind] = []

    def session(match: re.Match[str]) -> str:
        if not match[1]:
            kinds.extend(("session", "action"))
        day = last_session()
        return dates.add(match, (day, day)) if day else " "

    text = dates.take(LAST_SESSION.sub(session, text))
    for pattern, named in NAMES:
        if pattern.search(text):
            kinds.extend(named)
    since, until = dates.span()
    return WaveMemorySearch(
        words=search_words(text)[:8],
        kinds=list(dict.fromkeys(kinds)),
        since=since,
        until=until,
    )


def read_question(
    message: str, today: date, last_session: Callable[[], date | None]
) -> WaveMemorySearch | None:
    """What a plain question about the past asks for, or None for any other message."""
    if _find(message, UPCOMING):
        return WaveMemorySearch(kinds=["upcoming"])
    question = _find(message, QUESTION)
    if question is None or ELSEWHERE.search(question):
        return None
    asked = _read(question, today, last_session)
    return asked if asked.words or asked.kinds or asked.until else None


def follow_up(
    message: str,
    earlier: WaveMemorySearch,
    today: date,
    last_session: Callable[[], date | None],
) -> FollowUp | None:
    """What a short message right after an answer from the records asks about it, if anything."""
    text = THANKS.sub("", " ".join(message.casefold().replace("’", "'").split()), count=1)
    if SAME.fullmatch(text):
        return FollowUp(earlier, same=True, fixed=True)
    match = MORE.fullmatch(text) or INSTEAD.fullmatch(text)
    if match is None or ELSEWHERE.search(text):
        return None
    more = match.re is MORE
    about = match["about"] or ""
    asked = _read(about, today, last_session)
    changes: dict = {}
    if asked.words:
        # Another subject, so the dates and kinds of the first one no longer count.
        changes = {"words": asked.words, "kinds": asked.kinds, "since": None, "until": None}
    elif asked.kinds:
        changes = {"kinds": asked.kinds}
    if asked.until:
        changes |= {"since": asked.since, "until": asked.until}
    if not (changes or more):
        return None
    rest = _Dates(today).take(about)
    return FollowUp(
        earlier.model_copy(update=changes),
        more=more,
        fixed=re.fullmatch(rf"(?: *(?:about|on|from|in|since|before|after|{THAT})\b)* *", rest)
        is not None,
    )
