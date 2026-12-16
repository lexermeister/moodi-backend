from contextlib import suppress
from datetime import UTC, date, datetime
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

_FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "demo_transcripts"
_CASES: dict[DemoCase, tuple[str, str]] = {
    "low-mood": ("low-mood.txt", "Maya"),
    "social-anxiety": ("social-anxiety.txt", "Ravi"),
    "perfectionism": ("perfectionism.txt", "Leila"),
    "mood-check-in": ("mood-check-in.txt", "Maya"),
}
DEMO_SESSION_DATE = date(2027, 5, 10)


def save_demo_transcript(directory: Path, case: DemoCase) -> CompletedTranscription:
    fixture, client = _CASES[case]
    lines = (_FIXTURES / fixture).read_text(encoding="utf-8").splitlines()
    turns = []
    for line in lines:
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
        completed_at=datetime.now(UTC),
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
