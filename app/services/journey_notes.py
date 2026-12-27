"""Keep each confirmed note as its own dated file in one workspace.

Nothing here reaches a reminder, a summary or a shared report. Wave can find a note again when the
person asks about it, which is the only time a saved note reaches a model.
"""

from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from threading import RLock
from uuid import UUID

from pydantic import ValidationError

from app.schemas.journey_notes import JourneyNote, UpdateJourneyNoteRequest
from app.services.actions import ActionService, ActionStorageError

FOLDER = "journey-notes"


class JourneyNoteNotFound(Exception):
    pass


class JourneyNoteConflict(Exception):
    pass


class JourneyNoteStorageError(Exception):
    pass


class JourneyNoteService:
    def __init__(self, directory: Path, now: Callable[[], datetime] | None = None) -> None:
        self.now = now or (lambda: datetime.now(UTC))
        self.directory = directory / FOLDER
        self._lock = RLock()

    def _path(self, note_id: UUID) -> Path:
        return self.directory / f"{note_id}.json"

    def _read(self, path: Path) -> JourneyNote:
        try:
            return JourneyNote.model_validate_json(path.read_bytes())
        except FileNotFoundError as error:
            raise JourneyNoteNotFound("That note is no longer here") from error
        except (OSError, ValidationError) as error:
            raise JourneyNoteStorageError("Failed to read a note") from error

    def _write(self, note: JourneyNote) -> JourneyNote:
        try:
            ActionService._atomic_write(self._path(note.id), note.model_dump(mode="json"))
        except ActionStorageError as error:
            raise JourneyNoteStorageError("Failed to save a note") from error
        return note

    def list(self) -> list[JourneyNote]:
        """Newest day first, and the latest note first within a day."""
        with self._lock:
            paths = self.directory.glob("*.json") if self.directory.is_dir() else []
            notes = [self._read(path) for path in paths]
        return sorted(notes, key=lambda note: (note.day, note.created_at), reverse=True)

    def create(self, note_id: UUID, day: date, text: str, feeling: str | None) -> JourneyNote:
        """Save a confirmed note. Repeating the same confirmation returns the first one."""
        with self._lock:
            if self._path(note_id).exists():
                return self._read(self._path(note_id))
            now = self.now()
            return self._write(
                JourneyNote(
                    id=note_id,
                    day=day,
                    text=text,
                    feeling=feeling,
                    created_at=now,
                    updated_at=now,
                    revision=1,
                )
            )

    def update(self, note_id: UUID, request: UpdateJourneyNoteRequest) -> JourneyNote:
        with self._lock:
            note = self._read(self._path(note_id))
            if note.revision != request.expected_revision:
                raise JourneyNoteConflict("This note changed somewhere else")
            changes = request.model_dump(exclude={"expected_revision"})
            return self._write(
                JourneyNote.model_validate(
                    note.model_dump()
                    | changes
                    | {"revision": note.revision + 1, "updated_at": self.now()}
                )
            )

    def delete(self, note_id: UUID) -> None:
        with self._lock:
            try:
                self._path(note_id).unlink()
            except FileNotFoundError as error:
                raise JourneyNoteNotFound("That note is no longer here") from error
            except OSError as error:
                raise JourneyNoteStorageError("Failed to delete a note") from error
