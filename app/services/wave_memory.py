"""Find what someone already saved, so Wave can bring it back in a later chat.

A fact is read from the live record each time, so an edit or deletion always applies. Nothing here
stores a copy, writes a record or asks a model. Drafts, unreviewed summaries and earlier chats are
never facts.
"""

import re
from collections.abc import Callable, Collection, Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from functools import cached_property
from uuid import UUID
from zoneinfo import ZoneInfo

from starlette.datastructures import State

from app.schemas.actions import (
    Action,
    ActivityAction,
    MoodAction,
    MoodEntry,
    PracticeAction,
    TodoAction,
)
from app.schemas.activity_attempts import ActivityAttempt
from app.schemas.practice_attempts import PracticeAttempt, relaxed_score
from app.schemas.wave import WaveMemoryKind, WaveMemorySearch
from app.services.action_schedule import occurrence_schedule
from app.services.session_insights_review import (
    InsightsReviewConflictError,
    InsightsReviewDraftNotFoundError,
    InsightsReviewNotFoundError,
)
from app.services.wave_recall import search_words
from app.services.wave_response import REPORT_OUTCOMES, clock_label, listed
from app.services.wave_ui import label, sentence

MOST_FACTS = 8
LONGEST_FACT = 240
LONGEST_REPLY = 1300
FOUND = "Here’s what I found in what you’ve saved."
CLOSEST = "Here’s the closest I found in what you’ve saved."
MORE = "There’s more. Ask about a date or a detail to narrow it down."
NOT_FOUND = (
    "I couldn’t find that in what you’ve saved. I can look through your reviewed session "
    "summaries, plan, check-ins and notes, but not past chats."
)
GONE = "What I found then has since been changed or deleted."
REST_GONE = "Some of what I found then has since been changed or deleted, so it isn’t shown."
NO_MORE = "That’s everything I found about that in what you’ve saved."
HEADINGS = {
    "note": "Your note",
    "check_in": "Mood check-in",
    "session": "Session summary",
    "outcome": "What you logged",
    "upcoming": "Coming up",
}
PLAN_HEADINGS = {
    "active": "In your plan now",
    "completed": "Finished",
    "paused": "Paused",
    "superseded": "No longer in your plan",
    "ended": "No longer in your plan",
}
SAME = {
    "angry": "anger",
    "anxiety": "anxious",
    "asleep": "sleep",
    "ate": "eat",
    "awake": "wake",
    "drank": "drink",
    "fought": "fight",
    "met": "meet",
    "ran": "run",
    "slept": "sleep",
    "swam": "swim",
    "taught": "teach",
    "went": "go",
    "woke": "wake",
}
# Different words for one thing, used only when none of those someone used is found. People are left
# out, because “husband” and “boyfriend” may not be the same person.
RELATED = (
    "asleep awake bed bedtime drowsy insomnia nap sleep sleepless sleepy tired wake",
    "afraid anxiety anxious fear nervous panic scared stress stressed tense worried worry",
    "cry crying depressed depression hopeless low sad unhappy upset",
    "anger angry annoyed argue argument fight frustrated irritated mad",
    "alone isolated loneliness lonely",
    "boss colleague deadline job manager office work workload",
    "exercise gym run sport swim walk workout yoga",
)


@dataclass(frozen=True)
class Fact:
    """One saved thing: where it is stored, the day it is about and how it reads."""

    source: str
    kind: WaveMemoryKind
    day: date | None
    text: str
    status: str | None = None
    # Wording that can match a search but is not shown.
    also: str = ""


@dataclass(frozen=True)
class Found:
    facts: list[Fact] = field(default_factory=list)
    more: int = 0
    # The facts that match the most of what was asked, never by a related word alone.
    best: list[Fact] = field(default_factory=list)


def stem(word: str) -> str:
    word = SAME.get(word, word)
    for ending, instead in (("ies", "y"), ("ied", "y"), ("ing", ""), ("ed", ""), ("s", "")):
        if word.endswith(ending) and len(word) - len(ending) >= 3 and not word.endswith("ss"):
            word = word[: -len(ending)] + instead
            # “Swimming” and “stopped” double a letter.
            if ending in ("ing", "ed") and word[-1] == word[-2] and word[-1] not in "ls":
                word = word[:-1]
            break
    return word


def stems(words: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(stem(word) for word in search_words(" ".join(words))))


def related(words: Collection[str], used: Collection[str]) -> list[str]:
    """Other ways to say the words that were not found."""
    groups = [dict.fromkeys(stem(word) for word in group.split()) for group in RELATED]
    return [
        word
        for group in groups
        if group.keys() & set(words) and not group.keys() & set(used)
        for word in group
    ]


def _tokens(text: str) -> Iterator[re.Match[str]]:
    return re.finditer(r"[^\W_]+", text)


def _alike(one: str, other: str) -> bool:
    short, long = sorted((one, other), key=len)
    return short == long or (len(short) >= 5 and long.startswith(short))


def _hits(fact: Fact, words: Iterable[str]) -> set[str]:
    """The words, as stems, that this fact uses."""
    has = {stem(token[0]) for token in _tokens(f"{fact.text} {fact.also}".casefold())}
    return {word for word in words if any(_alike(word, other) for other in has)}


def mentions(fact: Fact, words: Iterable[str]) -> bool:
    return bool(_hits(fact, words))


def _clip(text: str, words: list[str]) -> str:
    """Keep a long text readable: the part around the first word that matched."""
    text = " ".join(text.split())
    if len(text) <= LONGEST_FACT:
        return text
    match = next(
        (
            token.start()
            for token in _tokens(text)
            if any(_alike(stem(token[0].casefold()), word) for word in words)
        ),
        0,
    )
    start = max(0, match - LONGEST_FACT // 3)
    start = text.index(" ", start) + 1 if start else 0
    end = start + LONGEST_FACT
    if end >= len(text):
        return f"…{text[start:]}"
    return f"{'…' if start else ''}{text[start:end].rsplit(' ', 1)[0]}…"


def _short(fact: Fact, words: Iterable[str] = ()) -> str:
    # An action starts with its name and dates, and those matter more than the word that matched.
    return _clip(fact.text, [] if fact.kind == "action" else list(words))


def _quote(text: str | None) -> str | None:
    return f"“{text.strip().rstrip('.')}”" if text and text.strip() else None


def _sentences(*parts: str | None) -> str:
    return ". ".join(part.strip().rstrip(".") for part in parts if part and part.strip())


class WaveMemory:
    def __init__(self, services: State, zone: ZoneInfo, today: date):
        self.services = services
        self.actions = services.action_service
        self.zone = zone
        self.today = today

    # --- Reading records -------------------------------------------------------------------------

    @cached_property
    def saved_actions(self) -> list[Action]:
        return self.actions.list_actions()

    @cached_property
    def sessions(self) -> dict[UUID, tuple[date | None, list[Fact]]]:
        """The reviewed summary of each session the person can still see."""
        reviews, history = (
            self.services.session_insights_review_service,
            getattr(self.services, "history", None),
        )
        sessions = {}
        for recording_id in reviews.recording_ids():
            if history and not history.includes(recording_id):
                continue
            if self.services.recording_storage.is_removed(recording_id):
                continue
            try:
                review = reviews.load(recording_id)
            except (
                InsightsReviewConflictError,
                InsightsReviewDraftNotFoundError,
                InsightsReviewNotFoundError,
            ):
                continue
            day = self.session_day(recording_id)
            sessions[recording_id] = (
                day,
                [
                    Fact(f"session:{recording_id}:{item.item_id}", "session", day, text)
                    for section in review.sections
                    for item in section.items
                    # A line they removed is saved without its text.
                    if (text := item.displayed_text)
                ],
            )
        return sessions

    def session_day(self, recording_id: UUID) -> date | None:
        draft = self.services.session_insights_service.load_completed(recording_id)
        return draft.session_date if draft else None

    def last_session(self) -> date | None:
        days = [day for day, _ in self.sessions.values() if day and day <= self.today]
        return max(days, default=None)

    def _notes(self) -> Iterator[Fact]:
        for note in self.services.journey_note_service.list():
            felt = note.feeling and f"You felt: {note.feeling}"
            yield Fact(f"note:{note.id}", "note", note.day, _sentences(note.text, felt))

    def _summaries(self) -> Iterator[Fact]:
        for _, facts in self.sessions.values():
            yield from facts

    def _check_ins(self) -> Iterator[Fact]:
        for action in self.saved_actions:
            if isinstance(action, MoodAction):
                for entry in self.actions.list_entries(action.id):
                    if entry.status == "confirmed":
                        yield Fact(
                            f"mood:{entry.id}",
                            "check_in",
                            entry.values.relevant_date,
                            self._check_in(entry),
                        )

    @staticmethod
    def _check_in(entry: MoodEntry) -> str:
        values = entry.values
        ratings = [
            f"{name} {value}/10"
            for name, value in (
                ("mood", values.mood_value),
                ("energy", values.energy_value),
                ("sleep quality", values.sleep_quality_value),
                ("motivation", values.motivation_value),
            )
            if value is not None
        ]
        if values.mood_label:
            ratings.insert(0, f"mood “{values.mood_label}”")
        at = values.entry_time.astimezone(UTC) + timedelta(minutes=values.timezone_offset_minutes)
        feelings = [*values.feelings, *filter(None, [values.custom_feeling])]
        return _sentences(
            sentence(", ".join(ratings) or "checked in") + f" at {clock_label(f'{at:%H:%M}')}",
            f"You felt: {', '.join(feelings)}" if feelings else None,
            *(_quote(text) for text in (values.context, values.thoughts, values.actions_taken)),
            *(_quote(answer.answer) for answer in values.reflection_answers),
        )

    def _plan(self) -> Iterator[Fact]:
        for action in self.saved_actions:
            if not self.actions.action_is_confirmed(action):
                continue
            session_day = self.session_day(action.recording_id)
            day = session_day or action.created_at.astimezone(self.zone).date()
            status, finished, due = action.state, None, None
            if isinstance(action, TodoAction):
                due = action.settings.due_date
                if action.completed_at:
                    status, finished = "completed", self._local_day(action, action.completed_at)
            elif isinstance(action, MoodAction) and status == "active":
                end = action.settings.end_date
                status = "ended" if end and end < self.today else status
            yield Fact(
                f"action:{action.id}",
                "action",
                day,
                _sentences(
                    self._named(action),
                    due and f"Due {self.date_name(due)}",
                    f"{'Agreed' if session_day else 'Added'} {self.date_name(day)}",
                    finished and f"Finished {self.date_name(finished)}",
                    self._task(action),
                ),
                status=status,
                also=action.settings.exact_task,
            )

    @staticmethod
    def _named(action: Action) -> str:
        often = None if isinstance(action, TodoAction) else action.settings.frequency
        return f"{sentence(label(action))}, {often}" if often else sentence(label(action))

    @staticmethod
    def _task(action: Action) -> str | None:
        """The first line of the agreed wording, when the name does not already say it."""
        task = action.settings.exact_task.strip().splitlines()[0]
        return None if task.casefold() == label(action).casefold() else task

    def _local_day(self, action: TodoAction, at: datetime) -> date:
        return at.astimezone(self.actions.todo_outcome_zone(action, self.zone.key)).date()

    def _outcomes(self) -> Iterator[Fact]:
        for action in self.saved_actions:
            if isinstance(action, TodoAction):
                yield from self._todo_outcomes(action)
                continue
            if isinstance(action, MoodAction):
                continue
            attempts = (
                self.services.activity_attempt_service
                if isinstance(action, ActivityAction)
                else self.services.practice_attempt_service
            ).list_attempts(action.id)
            for attempt in attempts:
                if attempt.status == "confirmed":
                    rated = isinstance(attempt, PracticeAttempt) and (
                        attempt.tension_before is not None or attempt.tension_after is not None
                    )
                    yield Fact(
                        f"{'activity' if isinstance(action, ActivityAction) else 'practice'}"
                        f":{attempt.id}",
                        "outcome",
                        attempt.relevant_date or attempt.created_at.astimezone(self.zone).date(),
                        self._attempt(action, attempt),
                        # Someone can still ask about their tension, which is what was stored.
                        also=action.settings.exact_task + (" tension" if rated else ""),
                    )

    @staticmethod
    def _attempt(
        action: ActivityAction | PracticeAction, attempt: ActivityAttempt | PracticeAttempt
    ) -> str:
        name, details, words = label(action), [REPORT_OUTCOMES[attempt.outcome]], []
        if attempt.actual_minutes:
            minutes = f"{attempt.actual_minutes:g}"
            details.append(f"{minutes} minute{'' if minutes == '1' else 's'}")
        if isinstance(attempt, ActivityAttempt):
            name = attempt.selection.label
            felt = _quote(attempt.feelings_after)
            words = [_quote(attempt.how_it_went), felt and f"Felt after: {felt}"]
        else:
            # As the app shows it, where a higher score is more relaxed.
            relaxed = [
                f"{relaxed_score(value)}/10 {when}"
                for value, when in (
                    (attempt.tension_before, "before"),
                    (attempt.tension_after, "after"),
                )
                if value is not None
            ]
            if relaxed:
                details.append(f"relaxed {listed(relaxed)}")
            words = [_quote(attempt.notes)]
        return _sentences(f"{sentence(name)}: {', '.join(details)}", *words)

    def _todo_outcomes(self, action: TodoAction) -> Iterator[Fact]:
        name, task = sentence(label(action)), action.settings.exact_task
        # A later entry for the same day corrects the one before it.
        logged = {(entry.occurrence_date, entry.relevant_date): entry for entry in action.outcomes}
        for (occurrence, day), entry in logged.items():
            done = self.actions.todo_completed_at(action, occurrence)
            later = None
            if done and entry.outcome != "completed":
                later = f"Finished later, on {self.date_name(self._local_day(action, done))}"
            yield Fact(
                f"todo:{entry.id}",
                "outcome",
                day,
                _sentences(f"{name}: {REPORT_OUTCOMES[entry.outcome]}", later, _quote(entry.note)),
                also=task,
            )
        # A tick in the to-do list completes it without a report.
        finished = {entry.local_date: entry.local_date for entry in action.occurrence_completions}
        if action.completed_at:
            finished[None] = self._local_day(action, action.completed_at)
        reported = {key[0] for key, entry in logged.items() if entry.outcome == "completed"}
        for occurrence, day in finished.items():
            if occurrence not in reported:
                yield Fact(
                    f"todo:{action.id}:{day}", "outcome", day, f"{name}: complete", also=task
                )

    def _upcoming(self) -> Iterator[Fact]:
        appointment = self.services.session_reminder_service.load().appointment
        if appointment and appointment.date >= self.today:
            yield Fact(
                "session:next",
                "upcoming",
                appointment.date,
                f"Your next session at {clock_label(appointment.time)}",
            )
        for action in self.saved_actions:
            if action.state != "active" or not self.actions.action_is_confirmed(action):
                continue
            if isinstance(action, TodoAction) and action.completed_at:
                continue
            schedule = action.schedule
            day = action.settings.due_date if isinstance(action, TodoAction) else None
            if schedule and (dates := occurrence_schedule(schedule, schedule.time or "00:00")):
                day = next(dates.dates_from(self.today), None)
            if day and day >= self.today:
                at = f" at {clock_label(schedule.time)}" if schedule and schedule.time else ""
                yield Fact(
                    f"due:{action.id}",
                    "upcoming",
                    day,
                    sentence(label(action)) + at,
                    also=action.settings.exact_task,
                )

    def all(self, kinds: Iterable[WaveMemoryKind] = ()) -> list[Fact]:
        readers: dict[WaveMemoryKind, Callable[[], Iterator[Fact]]] = {
            "note": self._notes,
            "check_in": self._check_ins,
            "session": self._summaries,
            "action": self._plan,
            "outcome": self._outcomes,
            "upcoming": self._upcoming,
        }
        return [fact for kind in kinds or readers for fact in readers[kind]()]

    # --- Finding and telling ---------------------------------------------------------------------

    def search(self, asked: WaveMemorySearch, skip: Collection[str] = ()) -> Found:
        """The few facts that match every date and kind, and at least one word, that were given."""
        words = stems(asked.words)
        exact = self._matching(self.all(asked.kinds), words, asked, skip)
        if not exact and words and asked.kinds:
            # The word says what they meant. The kind was only a guess at where it is.
            exact = self._matching(self.all(), words, asked, skip)
        used = set().union(*(hits for hits, _ in exact))
        others = related(words, used)
        found = {fact.source for _, fact in exact}
        close = self._matching(self.all(), others, asked, found.union(skip)) if others else []
        soonest = asked.kinds == ["upcoming"]
        for matching in (exact, close):
            matching.sort(
                key=lambda item: (
                    len(item[0]),
                    -item[1].day.toordinal() if soonest else _age(item[1]),
                ),
                reverse=True,
            )
        # What someone named comes first. A related word can only fill the places that are left.
        kept = [
            (len(hits), replace(fact, text=_short(fact, [*words, *others])))
            for hits, fact in (exact + close)[:MOST_FACTS]
        ]
        named = kept[: len(exact)]
        most = max((count for count, _ in named), default=0)
        return Found(
            facts=[fact for _, fact in kept],
            more=len(exact or close) - len(named if exact else kept),
            best=[fact for count, fact in named if count == most],
        )

    def reviewed_lines(self, recording_ids: Collection[UUID]) -> Found:
        """What the reviewed summaries of these sessions say, for a question about their reasons."""
        facts = [
            replace(fact, text=_short(fact))
            for recording_id, (_, lines) in self.sessions.items()
            if recording_id in recording_ids
            for fact in lines
        ]
        return Found(facts=facts[:MOST_FACTS], more=max(0, len(facts) - MOST_FACTS))

    def again(self, sources: Collection[str]) -> Found:
        """The records an answer showed, as they are now."""
        facts = [replace(fact, text=_short(fact)) for fact in self.all() if fact.source in sources]
        facts.sort(key=_age, reverse=True)
        return Found(facts=facts, best=facts)

    @staticmethod
    def _matching(
        facts: list[Fact], words: list[str], asked: WaveMemorySearch, skip: Collection[str]
    ) -> list[tuple[set[str], Fact]]:
        matching = []
        for fact in facts:
            if fact.source in skip or (
                (asked.since or asked.until)
                and not (
                    fact.day
                    and (asked.since is None or fact.day >= asked.since)
                    and (asked.until is None or fact.day <= asked.until)
                )
            ):
                continue
            hits = _hits(fact, words)
            if hits or not words:
                matching.append((hits, fact))
        return matching

    def date_name(self, day: date) -> str:
        return f"{day:%B} {day.day}" + ("" if day.year == self.today.year else f", {day.year}")

    def tell(
        self,
        facts: list[Fact],
        more: int = 0,
        words: Collection[str] = (),
        missing: bool = False,
    ) -> tuple[str, list[str]]:
        """Write the facts as they are saved, under what they are and when they happened.

        Returns the text and the sources of the facts that fit in it. `words` are the person's own.
        When none of the facts uses one, the text does not claim to be what they asked for.
        `missing` says that some of what they are asking about is no longer there.
        """
        # What is true now comes before what happened, and the latest of that comes first.
        current = [fact for fact in facts if fact.kind in ("action", "upcoming")]
        earlier = sorted((fact for fact in facts if fact not in current), key=_age, reverse=True)
        named = not words or any(mentions(fact, words) for fact in facts)
        text, heading, sources = FOUND if named else CLOSEST, None, []
        ending, gone = f"\n\n{MORE}", f"\n\n{REST_GONE}" if missing else ""
        for fact in current + earlier:
            above = (
                PLAN_HEADINGS[fact.status or "active"]
                if fact.kind == "action"
                else HEADINGS[fact.kind]
            )
            if fact.kind != "action" and fact.day:
                above += f" · {self.date_name(fact.day)}"
            added = f"\n• {fact.text}"
            if above != heading:
                added = f"\n\n{above}{added}"
            if len(text + added + ending + gone) > LONGEST_REPLY:
                more += 1
                break
            text, heading = text + added, above
            sources.append(fact.source)
        return text + (ending if more else "") + gone, sources


def shows_records(text: str) -> bool:
    """Whether this is an earlier reply that `tell` wrote, even if an app cut it short."""
    text = " ".join(text.replace("’", "'").split())
    return any(start.replace("’", "'") in text for start in (FOUND, CLOSEST))


def _age(fact: Fact) -> int:
    return fact.day.toordinal() if fact.day else 0
