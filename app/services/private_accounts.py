"""One trusted Supabase project and a new, dedicated volume per private target."""

import asyncio
from collections.abc import Callable
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from fastapi import HTTPException, Request
from pydantic import AwareDatetime, BaseModel, StrictBool
from starlette.datastructures import State

from app.core.config import Settings
from app.services.reminder_scheduler import POLL_SECONDS, run_owner_reminders

MARKER = ".moodi-private-v1"


def reject_private_storage(path: Path) -> None:
    if any((parent / MARKER).exists() for parent in (path, *path.parents)):
        raise ValueError("Private account storage cannot be used for shared data or web assets")


def prepare_private_storage(settings: Settings) -> Path:
    assert settings.private_data_dir is not None
    root = settings.private_data_dir.resolve()
    if root.is_relative_to(settings.recordings_path) or settings.recordings_path.is_relative_to(
        root
    ):
        raise ValueError("Private and legacy storage must be disjoint")
    if not root.is_dir():
        raise ValueError("Mount and prepare the private directory before starting the service")
    reject_private_storage(root.parent)
    for parent in root.parents:
        if (parent / "index.html").exists():
            raise ValueError("Do not place private data under web assets")
        if (parent / "workspace-sessions.sqlite3").exists() or parent.name in {
            "actions",
            "workspaces",
        }:
            raise ValueError("Do not place private data inside shared storage")
    marker = root / MARKER
    # Tie this fresh volume to its identity provider, even across restarts.
    if not any(root.iterdir()):
        with marker.open("x") as out:
            out.write(str(settings.supabase_url))
    if (
        marker.is_symlink()
        or not marker.is_file()
        or marker.read_text() != str(settings.supabase_url)
    ):
        raise ValueError("Private storage must be empty or belong to this Auth project")
    return root


class AuthUser(BaseModel):
    id: UUID
    is_anonymous: StrictBool
    email_confirmed_at: AwareDatetime | None


class PrivateAccounts:
    def __init__(
        self, settings: Settings, auth: httpx.AsyncClient, configure: Callable[[State, Path], None]
    ) -> None:
        self.settings = settings
        self.auth = auth
        self.directory = prepare_private_storage(settings)
        self.configure = configure
        self.services: dict[UUID, State] = {}
        self.lock = Lock()

    async def verify(self, request: Request) -> UUID:
        headers = request.headers
        values = headers.getlist("authorization")
        scheme, _, token = values[0].partition(" ") if len(values) == 1 else ("", "", "")
        if (
            "x-moodi-workspace" in headers
            or scheme.lower() != "bearer"
            or not token
            or not token.isascii()
            or not token.isprintable()
            or " " in token
        ):
            raise HTTPException(401, "Sign in to continue.")
        try:
            # The Auth server validates the access token. Never trust a decoded JWT,
            # email address, client-supplied owner ID or editable user_metadata.
            response = await self.auth.get(
                "/auth/v1/user", headers={"Authorization": f"Bearer {token}"}
            )
            if response.status_code in {400, 401, 403}:
                raise HTTPException(401, "Please sign in again.")
            response.raise_for_status()
            user = AuthUser.model_validate_json(response.content)
        except (httpx.HTTPError, ValueError) as error:
            raise HTTPException(503, "Sign-in verification unavailable.") from error
        if (
            user.is_anonymous
            or not user.email_confirmed_at
            or user.id not in self.settings.private_user_ids
        ):
            raise HTTPException(403, "An invitation is required.")
        return user.id

    def for_owner(self, owner: UUID) -> State:
        # Keep service locks shared across concurrent requests, scoped to one owner.
        with self.lock:
            if owner not in self.settings.private_user_ids:
                raise ValueError("Account is not invited")
            directory = self.directory / str(owner)
            if directory.is_symlink():
                raise ValueError("Account storage cannot be a symbolic link")
            if owner not in self.services:
                services = State()
                self.configure(services, directory)
                self.services[owner] = services
            return self.services[owner]

    def _reminder_owners(self) -> list[UUID]:
        return [
            owner
            for owner in sorted(self.settings.private_user_ids)
            if self._has_action_storage(owner)
        ]

    def _has_action_storage(self, owner: UUID) -> bool:
        directory = self.directory / str(owner)
        paths = (directory, directory / "actions", directory / "actions" / "records")
        if any(path.is_symlink() for path in paths):
            return False
        session = directory / "actions" / "session-reminder.json"
        return all(path.is_dir() for path in paths) or (
            directory.is_dir()
            and (directory / "actions").is_dir()
            and not session.is_symlink()
            and session.is_file()
        )

    def _tick_owner(self, owner: UUID) -> None:
        if owner in self.settings.private_user_ids and self._has_action_storage(owner):
            self.for_owner(owner).reminder_scheduler.tick()

    async def watch_reminders(self, stop: asyncio.Event) -> None:
        if not self.settings.mood_reminders_enabled:
            return
        while not stop.is_set():
            owners = await asyncio.to_thread(self._reminder_owners)
            await run_owner_reminders(owners, self._tick_owner, stop)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                continue
