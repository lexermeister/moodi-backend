import re
import shutil
from pathlib import Path
from uuid import UUID

from app.services.journey_notes import FOLDER


class DemoResetError(Exception):
    """Raised when demo data cannot be removed completely."""


_RECORDING_FILE = re.compile(
    r"^(?P<id>[0-9a-f-]{36})(?:\.m4a|\.aac|\.wav|\.demo-session|\.transcript\.json|"
    r"\.insights\.json|\.insights-review\.json|\.next-session\.json|\.removed)$"
)
_TEMPORARY_FILE = re.compile(
    r"^\.(?P<id>[0-9a-f-]{36})(?:\.tmp|\.transcript\.tmp|"
    r"\.insights\.tmp|\.insights-review\.tmp|\.next-session\.json\.tmp)$"
)


class DemoResetService:
    def __init__(self, directory: Path, fixture_path: Path | None) -> None:
        self.directory = directory
        self.fixture_path = fixture_path.resolve() if fixture_path else None

    @staticmethod
    def _is_recording_file(name: str) -> bool:
        match = _RECORDING_FILE.fullmatch(name) or _TEMPORARY_FILE.fullmatch(name)
        if match is None:
            return False
        try:
            return str(UUID(match.group("id"))) == match.group("id")
        except ValueError:
            return False

    def reset(self) -> None:
        generated_directories = [
            self.directory / name for name in ("actions", "agent-runs", FOLDER)
        ]
        try:
            for path in generated_directories:
                if self.fixture_path and self.fixture_path.is_relative_to(path.resolve()):
                    raise DemoResetError("Transcript fixture is inside generated storage")
                if path.is_symlink():
                    raise DemoResetError("Generated storage is a symbolic link")
            for path in generated_directories:
                if path.exists():
                    shutil.rmtree(path)
            if not self.directory.exists():
                return
            for path in self.directory.iterdir():
                if not self._is_recording_file(path.name):
                    continue
                if self.fixture_path and path.resolve() == self.fixture_path:
                    continue
                path.unlink()
        except OSError as error:
            raise DemoResetError("Could not clear demo data") from error
