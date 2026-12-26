"""Build a portable library from this owner's server artifacts. No browser imports."""

import os
from contextlib import suppress
from datetime import UTC
from uuid import UUID, uuid4

from starlette.datastructures import State

from app.schemas.private_history import LibraryItem, Note, Schedule
from app.services.recording_storage import RecordingNotFoundError, RecordingStorage
from app.services.session_insights_review import (
    InsightsReviewConflictError,
    InsightsReviewNotFoundError,
)
from app.services.transcript_store import TranscriptStore


class PrivateHistory:
    def __init__(self, storage: RecordingStorage):
        self.storage = storage
        self.directory = storage.directory / "history"
        self.directory.mkdir(exist_ok=True)

    def add_recording(self, item: LibraryItem) -> None:
        try:
            self.save(item)
        except OSError:
            # No reference has been returned to the client. Roll back only this
            # newly allocated upload, preserving already indexed sessions.
            with suppress(OSError, RecordingNotFoundError):
                self.storage.find(item.id).unlink()
            raise

    def save(self, item: Schedule | Note | LibraryItem) -> None:
        name = f"{item.id}.item" if isinstance(item, LibraryItem) else type(item).__name__
        temporary = self.directory / f".{uuid4()}.tmp"
        try:
            with temporary.open("x") as out:
                out.write(item.model_dump_json())
                out.flush()
                os.fsync(out.fileno())
            temporary.replace(self.directory / name)
        finally:
            temporary.unlink(missing_ok=True)

    def load[T: Schedule | Note](self, model: type[T]) -> T | None:
        path = self.directory / model.__name__
        return model.model_validate_json(path.read_bytes()) if path.exists() else None

    def archive(self, recording_id: UUID) -> None:
        # Remove the library index only. Actions may still refer to this source.
        (self.directory / f"{recording_id}.item").unlink()

    def includes(self, recording_id: UUID) -> bool:
        return (self.directory / f"{recording_id}.item").exists()

    def library(self, services: State) -> list[dict]:
        store = TranscriptStore(self.storage.directory)
        result = []
        for path in self.directory.glob("*.item"):
            try:
                item = LibraryItem.model_validate_json(path.read_bytes())
            except FileNotFoundError:
                continue  # Another device just removed the index entry.
            rid = item.id
            audio = self.storage.find(rid)
            transcript = store.load(rid)
            insights = services.session_insights_service.load_completed(rid)
            row = {
                "id": rid,
                "backendRecordingId": rid,
                "fileName": audio.name,
                "sizeBytes": audio.stat().st_size,
                "durationMs": item.duration_ms,
                "createdAt": item.created_at.astimezone(UTC),
                "sessionDate": item.session_date,
            }
            if transcript:
                row.update(
                    transcript=transcript.text,
                    transcriptionLanguages=transcript.languages,
                    transcriptTurns=[{"role": t.role, "text": t.text} for t in transcript.turns],
                )
            if insights:
                row.update(processingStatus="completed", sessionInsights=insights.response())
                with suppress(InsightsReviewNotFoundError, InsightsReviewConflictError):
                    row["sessionInsightsReview"] = (
                        services.session_insights_review_service.load_saved(rid)
                    )
            else:
                # A different device can finish an interrupted upload without re-uploading it.
                row.update(
                    processingStatus="failed",
                    failedStage="insights" if transcript else "transcription",
                    processingError="Processing is incomplete. Retry if it has stopped.",
                )
            result.append(row)
        return sorted(result, key=lambda row: row["createdAt"], reverse=True)
