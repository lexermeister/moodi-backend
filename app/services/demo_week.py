"""What happens in Maya's simulated week. Everything here is fictional.

The notes name nothing that might not have happened: a line about the breathing or the email is only
used when that approved action was simulated on that day or the evening before.
"""

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import date, timedelta


@dataclass(frozen=True)
class MoodDay:
    score: int
    note: str


@dataclass(frozen=True)
class PracticeDay:
    outcome: str
    share: float
    before: int
    after: int
    note: str


TODO_NOTE = "Sent one question, no apology. The report comes first and the slides can wait."
_TODO_DAY = MoodDay(
    7, "I finally asked which deadline comes first. I'd been carrying that question for days."
)
_LAST_DAY = MoodDay(
    6, "Looking back at my notes, there were more okay days than I would have guessed."
)
# The breathing comes after that evening's check-in, so it is only mentioned the day after.
_BREATHING_WORKDAYS = (
    MoodDay(
        5, "Tried the breathing last night. The morning felt less rushed, the afternoon didn't."
    ),
    MoodDay(4, "Breathing before bed last night. Then a late request today, and I was back at it."),
)
_BREATHING_WEEKENDS = (
    MoodDay(6, "Breathing before bed last night. Today I still thought about work, just less."),
)
_WORKDAYS = (
    MoodDay(4, "Long day. I skipped lunch and felt flat by the evening."),
    MoodDay(3, "Opened the laptop again after dinner. It felt like I'd wasted the whole day."),
    MoodDay(5, "Ate lunch outside for ten minutes. A bit less stuck afterwards."),
)
_WEEKENDS = (
    MoodDay(6, "Met a friend for coffee. I nearly cancelled, and I'm glad I didn't."),
    MoodDay(5, "Quiet day at home. Tired, but it wasn't a bad day."),
)
PRACTICE_DAYS = (
    PracticeDay("completed", 1, 7, 4, "Strange for the first minute. Then my shoulders came down."),
    PracticeDay("stopped_early", 0.6, 6, 6, "My phone rang, so I stopped. No real change tonight."),
    PracticeDay("completed", 1, 6, 3, "Easier to start this time. I went to bed without my email."),
)


# The presenter's one check-in, as docs/maya-demo.md tells them to type it. Wave keeps their words,
# so the note is either the whole line or the part that explains the score.
_PRESENTER_SCORE = 5
_PRESENTER_NOTES = {
    "lunch outside helped",
    "about a five. lunch outside helped",
    "please log my mood: five out of ten. lunch outside helped",
}
_SCRIPTED_DAYS = {
    _TODO_DAY,
    _LAST_DAY,
    *_BREATHING_WORKDAYS,
    *_BREATHING_WEEKENDS,
    *_WORKDAYS,
    *_WEEKENDS,
}


def is_scripted_mood(score: object, note: object) -> bool:
    """Whether this whole check-in was written for the demo. Nothing else is close enough."""
    if not isinstance(score, int) or not isinstance(note, str):
        return False
    if score == _PRESENTER_SCORE and note.removesuffix(".").lower() in _PRESENTER_NOTES:
        return True
    return MoodDay(score, note) in _SCRIPTED_DAYS


def mood_days(
    days: Iterable[date], breathing_days: Collection[date], todo_day: date | None
) -> dict[date, MoodDay]:
    """The same plan always gives the same week, so repeating a simulation changes nothing."""
    days = sorted(days)
    used: dict[tuple[MoodDay, ...], int] = {}
    result = {}
    for day in days:
        if day == todo_day:
            result[day] = _TODO_DAY
            continue
        if day == days[-1] and len(days) > 1:
            result[day] = _LAST_DAY
            continue
        weekend = day.weekday() >= 5
        if day - timedelta(days=1) in breathing_days:
            pool = _BREATHING_WEEKENDS if weekend else _BREATHING_WORKDAYS
        else:
            pool = _WEEKENDS if weekend else _WORKDAYS
        result[day] = pool[used.get(pool, 0) % len(pool)]
        used[pool] = used.get(pool, 0) + 1
    return result
