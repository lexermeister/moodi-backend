"""Read explicit 0–10 ratings from someone's own words, and which measure each one belongs to.

The planner proposes ratings. This decides which of them the person really gave: a number has to be
in their message, on this scale, and it stays with the measure they named beside it.
"""

import re
from dataclasses import dataclass, field

from app.schemas.session_insights import MoodMeasurement

WORDS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
MEASURES: dict[MoodMeasurement, str] = {
    "mood": r"mood",
    "energy": r"energy",
    "sleep_quality": r"(?:sleep quality|quality of (?:my )?sleep|sleep|slept)",
    "motivation": r"motivation",
}
UNITS = (
    r"(?:hours?|hrs?|h|minutes?|mins?|seconds?|days?|weeks?|months?|years?|times?|am|pm|"
    r"percent|o.clock|steps?|miles?|km|people)"
)
# A whole number from 0 to 10. A decimal, a time, an amount or another scale is not a rating.
RATING = re.compile(
    rf"(?<![\w.,/:])(?<!(?<!\d)[-–])(?P<value>10|\d|{'|'.join(WORDS)})"
    rf"(?:\s*(?:/|out of)\s*(?P<top>\w+))?"
    rf"(?![\w%:]|[.,]\d)(?!\s*(?:/|out of\b|{UNITS}\b))(?!\s+of\b)",
    re.IGNORECASE,
)
MARK = r"⟦(\d+)⟧"
MEASURE = "(?:my |the )?(?:" + "|".join(MEASURES.values()) + r")\b"
MEASURE_LIST = rf"{MEASURE}(?:\s*(?:,\s*and|,|and|&|/)\s*{MEASURE})*"
FILLER = (
    r"(?:was|is|were|are|at|as|about|around|roughly|like|maybe|probably|both|a|an|today|tonight|"
    r"overall|felt|feels?|levels?|score|rating|rated|only|just|still|also|really|went|dropped|"
    r"from|up|down|to|right now|currently|i.d say|more like|kind of|sort of)"
)
# These join two scores for the same measure, so neither one can be picked for the person.
EITHER = r"\s*(?:-|–|to|or|and then|then|,?\s*(?:no|actually|sorry|i mean|well)\s*,?)\s*"
AND = r"\s*(?:,\s*and|,|and|&)\s*"
FORWARD = re.compile(
    rf"\b(?P<measures>{MEASURE_LIST})(?:\s*[:=–-]|\s+{FILLER}\b)*\s*"
    rf"(?P<scores>{MARK}(?:(?:{EITHER}|{AND}){MARK})*)",
    re.IGNORECASE,
)
BACKWARD = re.compile(
    rf"(?P<scores>{MARK}(?:{AND}{MARK})*)\s*(?:for|on|in)?\s*(?P<measures>{MEASURE_LIST})",
    re.IGNORECASE,
)
PLAIN_ANSWER = re.compile(
    rf"(?:\s|,|about|around|maybe|probably|an?\b|i.d say|i would say|it was|say|like)*{MARK}\W*",
    re.IGNORECASE,
)
SHARED = re.compile(r"\b(?:both|all|everything|each)\b", re.IGNORECASE)
# What may stand around the scores in a message that gives nothing but scores.
AROUND = re.compile(r"(?:[\s.,;:!&]|\b(?:and|my|the|today(?:.s)?|overall)\b)*", re.IGNORECASE)


@dataclass
class Ratings:
    values: dict[MoodMeasurement, int] = field(default_factory=dict)
    # More than one score was given for the measure. Only the person can say which one counts.
    conflicts: dict[MoodMeasurement, list[int]] = field(default_factory=dict)


def read_ratings(
    message: str,
    proposed: dict[MoodMeasurement, int | None],
    asking: MoodMeasurement | None = None,
) -> Ratings:
    marked, scores = _marked(message)
    named, placed = _named(marked, scores)
    if asking and not named and len(scores) == 1 and PLAIN_ANSWER.fullmatch(marked):
        return Ratings(values={asking: scores[0]})

    free = [score for index, score in enumerate(scores) if index not in placed]
    shared = bool(SHARED.search(message))
    result = Ratings()
    for measure in MEASURES:
        found = set(named.get(measure, ()))
        value = proposed.get(measure)
        if value is not None and value not in found and value in free:
            found.add(value)
            if not shared:
                free.remove(value)
        if len(found) == 1:
            result.values[measure] = found.pop()
        elif found:
            result.conflicts[measure] = sorted(found)
    return result


def only_ratings(message: str, asking: MoodMeasurement | None = None) -> bool:
    """Whether the message is nothing but scores, each with the measure it belongs to.

    Then it has one meaning without a planner. A question, another day, another scale, someone
    else's mood or anything else they add makes it more than that.
    """
    marked, scores = _marked(message)
    named, placed = _named(marked, scores)
    if asking and not named and len(scores) == 1 and PLAIN_ANSWER.fullmatch(marked):
        return True
    rest = BACKWARD.sub(" ", FORWARD.sub(" ", marked))
    return bool(scores) and len(placed) == len(scores) and AROUND.fullmatch(rest) is not None


def _marked(message: str) -> tuple[str, list[int]]:
    """The message with every score replaced by its place in the list of scores."""
    scores: list[int] = []

    def mark(match: re.Match) -> str:
        if match["top"] and match["top"].casefold() not in {"10", "ten"}:
            return match[0]
        word = match["value"].casefold()
        scores.append(WORDS.index(word) if word in WORDS else int(word))
        return f"⟦{len(scores) - 1}⟧"

    return RATING.sub(mark, message), scores


def _named(marked: str, scores: list[int]) -> tuple[dict[MoodMeasurement, set[int]], set[int]]:
    """Every score with a measure named right beside it, and which scores those were."""
    named: dict[MoodMeasurement, set[int]] = {}
    placed: set[int] = set()

    def place(match: re.Match, either: bool) -> None:
        measures = _measures(match["measures"])
        text = match["scores"]
        indices = [int(index) for index in re.findall(MARK, text)]
        if len(measures) > 1 and len(indices) == len(measures):
            pairs = zip(measures, indices, strict=True)
        else:
            if len(measures) == 1 and either:
                # "5, 3 for energy" gives this measure one score. "5 or 6" gives it two.
                first = re.match(rf"{MARK}(?:{EITHER}{MARK})*", text, re.IGNORECASE)
                indices = [int(index) for index in re.findall(MARK, first[0])] if first else []
            pairs = ((measure, index) for measure in measures for index in indices)
        for measure, index in pairs:
            # Bare "sleep 7" could be hours. Leave it to the planner and the person's own check.
            if measure == "sleep_quality" and "quality" not in match["measures"].casefold():
                continue
            named.setdefault(measure, set()).add(scores[index])
            placed.add(index)

    for match in FORWARD.finditer(marked):
        place(match, True)
    for match in BACKWARD.finditer(marked):
        if not placed & {int(index) for index in re.findall(MARK, match["scores"])}:
            place(match, False)
    return named, placed


def _measures(text: str) -> list[MoodMeasurement]:
    found = [
        (match.start(), measure)
        for measure, pattern in MEASURES.items()
        for match in re.finditer(rf"\b{pattern}\b", text, re.IGNORECASE)
    ]
    return [measure for _, measure in sorted(found)]
