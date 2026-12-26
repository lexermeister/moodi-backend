"""Demo time for one guest workspace.

Private accounts and standalone runs never build one of these, so their services read real time.
Workspace expiry and share links also stay on real time, even inside the demo.
"""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock

from app.services.actions import ActionService, ActionStorageError

# Set only while one simulated record is saved, and only for the code saving it.
_moment: ContextVar[datetime | None] = ContextVar("demo_moment", default=None)


class DemoClock:
    """Real time plus the distance this workspace has moved forward."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "demo" / "clock.json"
        self._lock = Lock()
        self.offset = self._load()

    def _load(self) -> timedelta:
        try:
            seconds = json.loads(self.path.read_bytes())["offset_seconds"]
            return max(timedelta(seconds=seconds), timedelta())
        except FileNotFoundError:
            return timedelta()
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
            raise ActionStorageError("Failed to load the demo clock") from error

    def now(self) -> datetime:
        return _moment.get() or datetime.now(UTC) + self.offset

    def advance_to(self, moment: datetime) -> None:
        """Move forward to `moment`. Demo time never goes back."""
        with self._lock:
            offset = moment - datetime.now(UTC)
            if offset <= self.offset:
                return
            ActionService._atomic_write(self.path, {"offset_seconds": offset.total_seconds()})
            self.offset = offset

    @contextmanager
    def at(self, moment: datetime) -> Iterator[None]:
        """Save something as if it were `moment`, without moving time for anyone else."""
        token = _moment.set(moment)
        try:
            yield
        finally:
            _moment.reset(token)
