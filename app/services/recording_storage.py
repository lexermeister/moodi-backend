import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid4

from fastapi import UploadFile

DEMO_SESSION_SUFFIX = ".demo-session"
REMOVED_SUFFIX = ".removed"
CHUNK_SIZE_BYTES = 1024 * 1024

ALLOWED_CONTENT_TYPES_BY_EXTENSION = {
    ".aac": {"audio/aac", "audio/x-aac", "audio/vnd.dlna.adts"},
    ".m4a": {"audio/m4a", "audio/mp4", "audio/x-m4a"},
    ".wav": {"audio/vnd.wave", "audio/wav", "audio/wave", "audio/x-wav"},
}


class RecordingStorageError(Exception):
    """Base error raised while validating or storing an upload."""


class InvalidRecordingTypeError(RecordingStorageError):
    """Raised when an upload fails extension or MIME screening."""


class EmptyRecordingError(RecordingStorageError):
    """Raised when an upload contains no bytes."""


class RecordingTooLargeError(RecordingStorageError):
    """Raised when an upload exceeds the configured limit."""


class RecordingNotFoundError(RecordingStorageError):
    """Raised when a stored recording cannot be found."""


@dataclass(frozen=True)
class SavedRecording:
    recording_id: UUID
    filename: str
    size_bytes: int


class RecordingStorage:
    def __init__(self, directory: Path, max_size_bytes: int) -> None:
        self.directory = directory
        self.max_size_bytes = max_size_bytes

    def prepare(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)

    def save(self, upload: UploadFile) -> SavedRecording:
        extension = self._validated_extension(upload)
        recording_id = uuid4()
        filename = f"{recording_id}{extension}"
        destination = self.directory / filename
        temporary = self.directory / f".{recording_id}.tmp"
        size_bytes = 0

        try:
            with temporary.open("xb") as output:
                while chunk := upload.file.read(CHUNK_SIZE_BYTES):
                    size_bytes += len(chunk)
                    if size_bytes > self.max_size_bytes:
                        raise RecordingTooLargeError(
                            f"Recording exceeds the {self.max_size_bytes}-byte upload limit"
                        )
                    output.write(chunk)

                if size_bytes == 0:
                    raise EmptyRecordingError("Recording must not be empty")

                output.flush()
                os.fsync(output.fileno())

            temporary.replace(destination)
        except (EmptyRecordingError, RecordingTooLargeError):
            self._remove_partial_file(temporary)
            raise
        except Exception as error:
            self._remove_partial_file(temporary)
            raise RecordingStorageError("Failed to save recording") from error

        return SavedRecording(
            recording_id=recording_id,
            filename=filename,
            size_bytes=size_bytes,
        )

    def find(self, recording_id: UUID, *, include_demo: bool = False) -> Path:
        extensions = tuple(ALLOWED_CONTENT_TYPES_BY_EXTENSION)
        if include_demo:
            extensions += (DEMO_SESSION_SUFFIX,)
        matches = [
            self.directory / f"{recording_id}{extension}"
            for extension in extensions
            if (self.directory / f"{recording_id}{extension}").is_file()
        ]

        if len(matches) != 1:
            raise RecordingNotFoundError(f"Recording {recording_id} was not found")

        return matches[0]

    def remove(self, recording_id: UUID) -> None:
        """Mark a session as deleted. Its files stay, because agreed actions still refer to them."""
        self.find(recording_id, include_demo=True)
        (self.directory / f"{recording_id}{REMOVED_SUFFIX}").touch()

    def is_removed(self, recording_id: UUID) -> bool:
        return (self.directory / f"{recording_id}{REMOVED_SUFFIX}").exists()

    @staticmethod
    def _remove_partial_file(path: Path) -> None:
        # Preserve the original storage failure if cleanup itself also fails.
        with suppress(OSError):
            path.unlink(missing_ok=True)

    @staticmethod
    def _validated_extension(upload: UploadFile) -> str:
        extension = Path(upload.filename or "").suffix.lower()
        content_type = (upload.content_type or "").split(";", maxsplit=1)[0].strip().lower()
        allowed_content_types = ALLOWED_CONTENT_TYPES_BY_EXTENSION.get(extension)

        if allowed_content_types is None or content_type not in allowed_content_types:
            raise InvalidRecordingTypeError(
                "Only M4A, AAC, and WAV uploads with a matching audio MIME type are supported"
            )

        return extension
