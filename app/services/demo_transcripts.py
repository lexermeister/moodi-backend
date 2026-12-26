from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import uuid4

from app.services.recording_storage import DEMO_SESSION_SUFFIX, RecordingStorageError
from app.services.transcript_store import (
    CompletedTranscription,
    TranscriptStore,
    TranscriptTurn,
)

type DemoCase = Literal["low-mood", "social-anxiety", "perfectionism", "mood-check-in"]

# Maya's full week, the session the demo controls work with.
MAYA_CASE: DemoCase = "low-mood"
NEXT_SESSION_DAYS = 7
NEXT_SESSION_TIME = "16:00"

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "demo_transcripts"
_CASES: dict[DemoCase, tuple[str, str]] = {
    "low-mood": ("low-mood.txt", "Maya"),
    "social-anxiety": ("social-anxiety.txt", "Ravi"),
    "perfectionism": ("perfectionism.txt", "Leila"),
    "mood-check-in": ("mood-check-in.txt", "Maya"),
}
DEMO_SESSION_DATE = date(2027, 5, 10)


def _spoken(day: date) -> str:
    return f"{day:%A}, {day:%B} {day.day}"


def maya_todo_day(session_day: date) -> date:
    """Three days after the session, or the Monday after that when it falls on a weekend."""
    day = session_day + timedelta(days=3)
    return day + timedelta(days=7 - day.weekday()) if day.weekday() >= 5 else day


def maya_dates(session_day: date) -> dict[str, str]:
    """The days Maya and her therapist name, counted from the day the sample is loaded."""
    breathing = [session_day + timedelta(days=days) for days in (2, 4, 6)]
    return {
        "session_day": _spoken(session_day),
        "mood_start_day": _spoken(session_day + timedelta(days=1)),
        "breathing_days": f"{breathing[0]:%A}, {breathing[1]:%A} and {breathing[2]:%A}",
        "breathing_start_day": _spoken(breathing[0]),
        "todo_day": _spoken(maya_todo_day(session_day)),
        "next_session_day": _spoken(session_day + timedelta(days=NEXT_SESSION_DAYS)),
    }


def demo_transcript_text(case: DemoCase, session_day: date) -> str:
    text = (_FIXTURES / _CASES[case][0]).read_text(encoding="utf-8")
    return text.format_map(maya_dates(session_day)) if case == MAYA_CASE else text


def save_demo_transcript(
    directory: Path,
    case: DemoCase,
    *,
    session_day: date = DEMO_SESSION_DATE,
    now: datetime | None = None,
) -> CompletedTranscription:
    client = _CASES[case][1]
    turns = []
    for line in demo_transcript_text(case, session_day).splitlines():
        speaker, separator, text = line.partition(": ")
        if separator and speaker in ("Therapist", client):
            turns.append(
                TranscriptTurn("speaker_1", "therapist", text)
                if speaker == "Therapist"
                else TranscriptTurn("speaker_2", "client", text)
            )
    if {turn.role for turn in turns} != {"therapist", "client"}:
        raise RecordingStorageError("Demo fixture does not contain both roles")

    recording_id = uuid4()
    completed = CompletedTranscription(
        recording_id=recording_id,
        text="\n".join(
            f"{'Therapist' if turn.role == 'therapist' else client}: {turn.text}" for turn in turns
        ),
        turns=turns,
        languages=["en"],
        model="fictional-transcript",
        role_model=None,
        role_prompt_version=None,
        completed_at=now or datetime.now(UTC),
    )
    TranscriptStore(directory).save(completed)
    try:
        # Register the transcript with the existing summary and review routes.
        (directory / f"{recording_id}{DEMO_SESSION_SUFFIX}").touch(exist_ok=False)
    except OSError as error:
        with suppress(OSError):
            (directory / f"{recording_id}.transcript.json").unlink(missing_ok=True)
        raise RecordingStorageError("Could not save the demo session") from error
    return completed
