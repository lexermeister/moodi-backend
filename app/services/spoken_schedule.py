"""Read the days and clock times a sentence states, without guessing.

Every mention keeps all the days or times it could mean. One candidate is a clear statement, several
are ambiguous, and none means the words contradict themselves or cannot be placed.
"""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date, time, timedelta

from app.schemas.session_insights import WEEKDAYS

_MONTHS = (
    *("january", "february", "march", "april", "may", "june"),
    *("july", "august", "september", "october", "november", "december"),
)
_NUMBERS = (
    *("one", "two", "three", "four", "five", "six"),
    *("seven", "eight", "nine", "ten", "eleven", "twelve"),
)
_TENS = {"fifteen": 15, "thirty": 30, "forty-five": 45, "forty five": 45}
_FIRST_TO_NINTH = (
    *("first", "second", "third", "fourth", "fifth"),
    *("sixth", "seventh", "eighth", "ninth"),
)
_ORDINALS = (
    *_FIRST_TO_NINTH,
    *("tenth", "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth"),
    *("sixteenth", "seventeenth", "eighteenth", "nineteenth", "twentieth"),
    *(f"twenty-{word}" for word in _FIRST_TO_NINTH),
    *("thirtieth", "thirty-first"),
)

# Every word that can be part of a date, for callers that allow nothing else.
DATE_WORDS = frozenset(
    (*WEEKDAYS, *_MONTHS, *_NUMBERS, *_TENS, *_ORDINALS, "forty", "twenty")
    + ("jan", "feb", "mar", "apr", "jun", "jul", "aug", "sep", "sept", "oct", "nov", "dec")
)

_WEEKDAY = rf"(?:{'|'.join(WEEKDAYS)})"
_MONTH = rf"(?:{'|'.join(_MONTHS)}|jan|feb|mar|apr|jun|jul|aug|sept?|oct|nov|dec)\b\.?"
DAY_NAME = rf"(?:{_WEEKDAY}|{_MONTH})"
_ORDINAL = rf"(?:\d{{1,2}}(?:st|nd|rd|th)|{'|'.join(sorted(_ORDINALS, key=len, reverse=True))})\b"
_DAY = rf"(?:{_ORDINAL}|\d{{1,2}}\b(?![:.]\d))"
_COUNT = rf"(?:a|\d|{'|'.join(_NUMBERS)})"
_HOUR = rf"(?:1[0-2]|0?[1-9]|{'|'.join(sorted(_NUMBERS, key=len, reverse=True))})\b"
_MINUTE_WORDS = r"(?:fifteen|thirty|forty[- ]five)\b"
# "Four seconds each" and "at one point" are not times of day.
_NOT_A_UNIT = (
    r"(?!\s*(?:-|%|percent|minutes?|seconds?|hours?|days?|weeks?|months?|years?|times?|out|of|"
    r"points?|things?|people|more|evenings?|nights?|mornings?|sessions?|breaths?|stage)\b)"
)

_DATE = re.compile(
    rf"\b(?P<iso>\d{{4}}-\d{{2}}-\d{{2}})\b"
    rf"|\b(?P<slash>\d{{1,2}}/\d{{1,2}}(?:/\d{{4}})?)\b"
    rf"|\b(?:(?P<named>{_WEEKDAY}),?\s+(?:the\s+)?)?"
    rf"(?:(?P<month>{_MONTH})\s+(?:the\s+)?(?P<day>{_DAY})(?!\s+times\b)"
    rf"|(?P<first_day>{_DAY})\s+(?:of\s+)?(?P<last_month>{_MONTH}))"
    rf"(?:,?\s+(?P<year>20\d{{2}})\b)?"
    rf"|\b{_WEEKDAY}\s+the\s+(?P<weekday_day>{_ORDINAL})"
    rf"|\b(?P<after_tomorrow>(?:the\s+)?day\s+after\s+tomorrow)\b"
    rf"|\b(?P<tomorrow>tomorrow)\b"
    rf"|\b(?:same|this)\s+(?:day\s+and\s+time|time|day)(?:\s+and\s+(?:day|place))?,?\s+"
    rf"(?P<same>next\s+week|in\s+{_COUNT}\s+weeks?)\b"
    rf"|\b(?P<exact_weeks>{_COUNT})\s+weeks?\s+(?:from\s+)?(?:today|now)\b"
    rf"|\bin\s+(?P<loose_weeks>{_COUNT})\s+weeks?\b"
    rf"|\b(?P<lead>(?:every(?:\s+other)?|last|next|a\s+week\s+(?:from|on))\s+)?"
    rf"(?P<weekday>{_WEEKDAY})(?P<plural>s)?\b(?P<trail>\s+(?:after\s+next|next\s+week))?"
)
_TIME = re.compile(
    rf"\b(?P<loose>(?:around|about|roughly|approximately|sometime|after|before|by|until|till|"
    rf"between|from)\s+)?(?:"
    rf"(?P<twelve>{_HOUR})(?:\s*[:.]\s*(?P<twelve_minute>[0-5]\d)|\s+(?P<twelve_words>"
    rf"{_MINUTE_WORDS}))?\s*(?P<half_day>am|pm)\b"
    rf"|(?P<clock>(?:[01]?\d|2[0-3]):[0-5]\d)\b"
    rf"|(?P<relation>half|quarter|ten|twenty|five)\s+(?P<side>past|after|to)\s+(?P<around>{_HOUR})"
    rf"|(?P<oclock>{_HOUR})\s+o'?\s?clock\b"
    rf"|(?P<worded>{_HOUR})\s+(?P<minute_words>{_MINUTE_WORDS})"
    rf"|(?P<parted>{_HOUR})(?=\s+in\s+the\s+(?:morning|afternoon|evening)\b)"
    rf"|(?P<noon>noon|midday)\b"
    rf"|(?:(?<=\bat\s)|(?<=\bsay\s)|(?<=\bmake\sit\s)|(?<=\bdo\s)|(?<=\bor\s))"
    rf"(?P<bare>{_HOUR}){_NOT_A_UNIT}"
    rf"|(?P<leading>(?<!\w\s)(?<!\d[:.]){_HOUR})(?=\s+(?:is|works|sounds|suits|it\s+is|then)\b)"
    rf")"
)
_RULED_OUT = re.compile(
    r"(?<!\bwhy )\b(?:not|never|can't|cannot|couldn't|won't|doesn't|don't|isn't|wasn't|except|"
    r"instead of|rather than|busy|away|closed|cancelled|canceled)\b"
)
_CLAUSE_END = re.compile(r"[,;:]\s|\s-\s|\bbut\b|\bso\b|\bthen\b")
_VAGUE_WEEK = re.compile(
    rf"\b(?:in|another|after|every)\s+{_COUNT}\s+weeks?\b|"
    r"(?<!last )(?<!past )\b(?:two|three|four|[2-4]|couple of|few|other)\s+weeks?\b|\bfortnight|"
    r"\bweek after\b|\bafter next\b|\bfollowing week\b|\bnext month\b|\bskip\b"
)
_NEXT_WEEK = re.compile(r"\bnext week\b")
_PART_OF_DAY = {"morning": range(0, 12), "afternoon": range(12, 18), "evening": range(16, 24)}


@dataclass(frozen=True)
class Stated[T]:
    candidates: frozenset[T]

    def is_exactly(self, value: T) -> bool:
        return self.candidates == {value}


def plain(text: str) -> str:
    """Lower case and simple punctuation. "4 p.m." becomes "4 pm", so it ends no sentence."""
    text = unicodedata.normalize("NFKC", text).translate(
        str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-"})
    )
    # The last dot of "4 p.m." also ends the sentence when a new one follows it.
    text = re.sub(r"\b([AaPp])\.\s?[Mm]\.(?=\s+[A-Z]|\s*$)", r"\1m.", text)
    text = re.sub(r"\b([AaPp])\.\s?[Mm]\b\.?", r"\1m", text)
    text = re.sub(r"(?<=\d)(?=[AaPp][Mm]\b)", " ", text)
    return " ".join(text.casefold().split())


def sentences(text: str) -> list[str]:
    return [part for part in re.split(r"(?<=[.!?])\s+", plain(text)) if part]


def stated_days(sentence: str, session_date: date | None, context: str = "") -> list[Stated[date]]:
    """Days in the sentence. Earlier talk about which week can leave a bare weekday unclear."""
    sentence = plain(sentence)
    context = plain(context)
    found = [
        frozenset(_day_candidates(match, sentence, context, session_date))
        for match in _DATE.finditer(sentence)
        if not _ruled_out(sentence, match)
    ]
    return [Stated(item) for item in _alternatives(sentence, found)]


def stated_times(sentence: str) -> list[Stated[time]]:
    sentence = plain(sentence)
    found = [
        frozenset(_time_candidates(match, sentence))
        for match in _TIME.finditer(sentence)
        if not _ruled_out(sentence, match)
    ]
    return [Stated(item) for item in _alternatives(sentence, found)]


def _alternatives[T](sentence: str, found: list[frozenset[T]]) -> list[frozenset[T]]:
    """ "Tuesday or Wednesday" settles neither, so each keeps both."""
    if len(set(found)) < 2 or not re.search(r"\bor\b", sentence):
        return found
    return [frozenset().union(*found)] * len(found)


def _ruled_out(sentence: str, match: re.Match[str]) -> bool:
    before = [item.end() for item in _CLAUSE_END.finditer(sentence, 0, match.start())]
    after = _CLAUSE_END.search(sentence, match.end())
    clause = sentence[before[-1] if before else 0 : after.start() if after else len(sentence)]
    return _RULED_OUT.search(clause) is not None


def _number(text: str) -> int:
    if text == "a":
        return 1
    return int(text) if text.isdigit() else _NUMBERS.index(text) + 1


def _month_day(text: str) -> int:
    digits = re.match(r"\d+", text)
    return int(digits[0]) if digits else _ORDINALS.index(text) + 1


def _calendar_day(year: int, month: int, day: int) -> list[date]:
    try:
        return [date(year, month, day)]
    except ValueError:
        return []


def _next_yearly(session_date: date | None, month: int, day: int) -> list[date]:
    if session_date is None:
        return []
    years = (session_date.year, session_date.year + 1)
    later = [
        item for year in years for item in _calendar_day(year, month, day) if item > session_date
    ]
    return later[:1]


def _day_candidates(
    match: re.Match[str], sentence: str, context: str, session_date: date | None
) -> list[date]:
    if match["iso"]:
        return _calendar_day(*(int(part) for part in match["iso"].split("-")))
    if match["slash"]:
        first, second, *year = (int(part) for part in match["slash"].split("/"))
        orders = {(first, second), (second, first)}
        return [
            item
            for month, day in orders
            for item in (
                _calendar_day(year[0], month, day)
                if year
                else _next_yearly(session_date, month, day)
            )
        ]
    if month := match["month"] or match["last_month"]:
        number = next(
            index for index, name in enumerate(_MONTHS, start=1) if name.startswith(month[:3])
        )
        day = _month_day(match["day"] or match["first_day"])
        options = (
            _calendar_day(int(match["year"]), number, day)
            if match["year"]
            else _next_yearly(session_date, number, day)
        )
        # "Sunday, January 5" for a Tuesday is a slip. Nobody can say which half was meant.
        return [
            item
            for item in options
            if match["named"] is None or WEEKDAYS[item.weekday()] == match["named"]
        ]
    if session_date is None:
        return []
    if match["after_tomorrow"]:
        return [session_date + timedelta(days=2)]
    if match["tomorrow"]:
        return [session_date + timedelta(days=1)]
    if match["same"]:
        counted = re.search(rf"in\s+({_COUNT})", match["same"])
        return [session_date + timedelta(weeks=_number(counted[1]) if counted else 1)]
    if match["exact_weeks"]:
        return [session_date + timedelta(weeks=_number(match["exact_weeks"]))]
    if match["loose_weeks"]:
        middle = session_date + timedelta(weeks=_number(match["loose_weeks"]))
        return [middle + timedelta(days=offset) for offset in range(-3, 4)]
    if match["weekday_day"]:
        name = match[0].split()[0]
        coming = (session_date + timedelta(days=offset) for offset in range(1, 63))
        matching = [item for item in coming if item.day == _month_day(match["weekday_day"])]
        return [item for item in matching[:1] if WEEKDAYS[item.weekday()] == name]
    return _weekday_candidates(match, sentence, context, session_date)


def _weekday_candidates(
    match: re.Match[str], sentence: str, context: str, session_date: date
) -> list[date]:
    wanted = WEEKDAYS.index(match["weekday"])
    ahead = (wanted - session_date.weekday()) % 7 or 7
    coming = session_date + timedelta(days=ahead)
    # Some people start the week on Sunday, so both readings of "next week" have to agree.
    monday = session_date - timedelta(days=session_date.weekday())
    sunday = session_date - timedelta(days=(session_date.weekday() + 1) % 7)
    in_next_week = [
        monday + timedelta(days=7 + wanted),
        sunday + timedelta(days=7 + (wanted + 1) % 7),
    ]
    lead = (match["lead"] or "").strip()
    if lead in {"every", "every other", "last"} or lead.startswith("a week") or match["plural"]:
        return [coming + timedelta(weeks=offset) for offset in range(8)]
    if _VAGUE_WEEK.search(f"{context} {sentence}") or "after next" in (match["trail"] or ""):
        return [coming + timedelta(weeks=offset) for offset in range(8)]
    if _NEXT_WEEK.search(sentence):
        return in_next_week
    if lead == "next":
        same_week = coming not in in_next_week or in_next_week[0] != in_next_week[1]
        return [coming, coming + timedelta(weeks=1)] if same_week else [coming]
    if _NEXT_WEEK.search(context):
        return [coming, *in_next_week]
    return [coming]


def _time_candidates(match: re.Match[str], sentence: str) -> list[time]:
    if match["loose"]:
        return []
    if match["noon"]:
        return [time(12)]
    if match["clock"]:
        hour, minute = (int(part) for part in match["clock"].split(":"))
        if hour > 12 or hour == 0 or match["clock"].startswith("0"):
            return [time(hour, minute)]
        return _either_half(hour, minute, sentence)
    if match["half_day"]:
        minute = int(match["twelve_minute"] or _TENS.get(_words(match["twelve_words"]), 0))
        hour = _number(match["twelve"].lstrip("0")) % 12
        return [time(hour + 12 * (match["half_day"] == "pm"), minute)]
    if match["relation"]:
        minutes = {"half": 30, "quarter": 15, "ten": 10, "twenty": 20, "five": 5}
        minute = minutes[match["relation"]]
        hour = _number(match["around"].lstrip("0"))
        if match["side"] == "to":
            hour, minute = (hour - 1) or 12, 60 - minute
        return _either_half(hour, minute, sentence)
    spoken = (
        match["oclock"] or match["worded"] or match["parted"] or match["bare"] or match["leading"]
    )
    minute = _TENS.get(_words(match["minute_words"]), 0)
    return _either_half(_number(spoken.lstrip("0")), minute, sentence)


def _words(text: str | None) -> str:
    return " ".join((text or "").split())


def _either_half(hour: int, minute: int, sentence: str) -> list[time]:
    """Four can be 4:00 or 16:00. A single part of day in the sentence settles it."""
    options = [time(hour % 12, minute), time(hour % 12 + 12, minute)]
    parts = {part for part in _PART_OF_DAY if re.search(rf"\b{part}\b", sentence)}
    if re.search(r"\b(?:tonight|at night)\b", sentence):
        parts.add("evening")
    if len(parts) != 1:
        return options
    hours = _PART_OF_DAY[parts.pop()]
    return [item for item in options if item.hour in hours]
