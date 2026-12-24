import asyncio
import shutil
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from secrets import token_urlsafe
from threading import RLock
from time import time
from uuid import uuid4

from starlette.datastructures import State

from app.core.logging import get_logger
from app.services.reminder_scheduler import POLL_SECONDS, run_owner_reminders

logger = get_logger("services.workspaces")


@dataclass(frozen=True)
class WorkspaceSession:
    workspace_id: str
    expires_at: int


class WorkspaceRegistry:
    """Manage guest sessions and keep one set of services per workspace in this process."""

    def __init__(
        self,
        root: Path,
        lifetime_seconds: int,
        configure: Callable[[State, Path], None],
    ) -> None:
        root.mkdir(parents=True, exist_ok=True)
        self.directory = root / "workspaces"
        self.database = root / "workspace-sessions.sqlite3"
        self.lifetime_seconds = lifetime_seconds
        self.configure = configure
        self.lock = RLock()
        self.services: dict[str, State] = {}
        self.in_use: Counter[str] = Counter()
        with closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS sessions (
                    token_hash TEXT PRIMARY KEY,
                    workspace_id TEXT UNIQUE NOT NULL,
                    expires_at INTEGER NOT NULL
                )"""
            )

    @staticmethod
    def _digest(token: str) -> str:
        return sha256(token.encode()).hexdigest()

    def _lookup(self, token: str | None) -> WorkspaceSession | None:
        if not token:
            return None
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                "SELECT workspace_id, expires_at FROM sessions "
                "WHERE token_hash = ? AND expires_at > ?",
                (self._digest(token), int(time())),
            ).fetchone()
        return WorkspaceSession(*row) if row else None

    def _create(self, previous: str | None = None) -> tuple[WorkspaceSession, str]:
        token = token_urlsafe(32)
        session = WorkspaceSession(str(uuid4()), int(time()) + self.lifetime_seconds)
        with closing(sqlite3.connect(self.database)) as connection, connection:
            if previous:
                connection.execute(
                    "UPDATE sessions SET expires_at = 0 WHERE workspace_id = ?", (previous,)
                )
            connection.execute(
                "INSERT INTO sessions VALUES (?, ?, ?)",
                (self._digest(token), session.workspace_id, session.expires_at),
            )
        return session, token

    def resume(self, token: str | None) -> tuple[WorkspaceSession, str]:
        with self.lock:
            session = self._lookup(token)
            if session and token:
                return session, token
            return self._create()

    def reset(
        self, token: str | None, workspace_id: str | None
    ) -> tuple[WorkspaceSession, str] | None:
        with self.lock:
            session = self._lookup(token)
            if session and session.workspace_id == workspace_id:
                return self._create(previous=session.workspace_id)
            return None

    @contextmanager
    def use(
        self, token: str | None, workspace_id: str | None
    ) -> Iterator[tuple[State | None, bool]]:
        with self.lock:
            session = self._lookup(token)
            services = None
            if session and session.workspace_id == workspace_id:
                services = self._acquire(session.workspace_id)
        try:
            yield services, session is not None
        finally:
            if services and session:
                self._release(session.workspace_id)

    @contextmanager
    def use_active(self, workspace_id: str) -> Iterator[State | None]:
        """Resolve a server-verified workspace ID and keep storage present for the request."""
        with self.lock, closing(sqlite3.connect(self.database)) as connection:
            active = connection.execute(
                "SELECT 1 FROM sessions WHERE workspace_id = ? AND expires_at > ?",
                (workspace_id, int(time())),
            ).fetchone()
            services = self._acquire(workspace_id) if active else None
        try:
            yield services
        finally:
            if services is not None:
                self._release(workspace_id)

    def _acquire(self, workspace_id: str) -> State:
        if workspace_id not in self.services:
            services = State()
            self.configure(services, self.directory / workspace_id)
            self.services[workspace_id] = services
        self.in_use[workspace_id] += 1
        return self.services[workspace_id]

    def _release(self, workspace_id: str) -> None:
        with self.lock:
            self.in_use[workspace_id] -= 1
            if not self.in_use[workspace_id]:
                del self.in_use[workspace_id]

    def _maintain(self, reminders_enabled: bool) -> list[str]:
        with self.lock, closing(sqlite3.connect(self.database)) as connection, connection:
            connection.execute("PRAGMA foreign_keys = ON")
            now = int(time())
            for (workspace_id,) in connection.execute(
                "SELECT workspace_id FROM sessions WHERE expires_at <= ?", (now,)
            ).fetchall():
                if self.in_use[workspace_id]:
                    continue
                directory = self.directory / workspace_id
                if directory.is_dir():
                    shutil.rmtree(directory)
                self.services.pop(workspace_id, None)
                connection.execute("DELETE FROM sessions WHERE workspace_id = ?", (workspace_id,))
            if not reminders_enabled:
                return []
            active = connection.execute(
                "SELECT workspace_id FROM sessions WHERE expires_at > ?", (now,)
            ).fetchall()
        return [workspace_id for (workspace_id,) in active]

    def _tick_workspace(self, workspace_id: str) -> None:
        with self.background_services(workspace_id) as services:
            if services is not None:
                services.reminder_scheduler.tick()

    @contextmanager
    def background_services(self, workspace_id: str) -> Iterator[State | None]:
        with self.lock, closing(sqlite3.connect(self.database)) as connection:
            directory = self.directory / workspace_id
            if (
                not connection.execute(
                    "SELECT 1 FROM sessions WHERE workspace_id = ? AND expires_at > ?",
                    (workspace_id, int(time())),
                ).fetchone()
                or directory.is_symlink()
                or (directory / "actions").is_symlink()
                or (directory / "actions" / "records").is_symlink()
                or not (directory / "actions").is_dir()
            ):
                services = None
            else:
                services = self._acquire(workspace_id)
        try:
            yield services
        finally:
            if services is not None:
                self._release(workspace_id)

    async def watch(self, stop: asyncio.Event, reminders_enabled: bool) -> None:
        while not stop.is_set():
            try:
                active = await asyncio.to_thread(self._maintain, reminders_enabled)
                await run_owner_reminders(active, self._tick_workspace, stop)
            except (OSError, sqlite3.Error) as error:
                logger.warning(
                    "event=workspace_maintenance_failed error_type=%s", type(error).__name__
                )
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                continue
