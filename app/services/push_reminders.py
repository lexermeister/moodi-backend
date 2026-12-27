import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.services.actions import ActionStorageError, ActionValidationError
from app.services.expo_push import ExpoPush
from app.services.mood_preparation import NEUTRAL_CARD
from app.services.mood_reminders import MoodReminderService
from app.services.recurring_reminders import RecurringReminderService
from app.services.reminder_grounding import is_sensitive
from app.services.reminder_scheduler import DELIVERY_WINDOW, local_day_expiry
from app.services.session_reminders import SessionReminderService
from app.services.todo_reminders import TodoReminderService

logger = get_logger("services.push_reminders")
TOKEN_PATTERN = re.compile(r"(?:ExpoPushToken|ExponentPushToken)\[[A-Za-z0-9_-]{1,96}\]")
REGISTRATION_TTL = timedelta(days=30)
RECEIPT_DELAY = timedelta(minutes=15)
RECEIPT_TTL = timedelta(hours=24)
HISTORY_TTL = timedelta(days=7)
MAX_DEVICES = 8
# Other people may see a locked screen, so this is all a notification says by default.
DISCREET_TITLE = "Moodi"
DISCREET_BODY = "You have a reminder in Moodi."


class PushCard(Protocol):
    @property
    def id(self) -> UUID: ...
    @property
    def published_at(self) -> datetime | None: ...
    @property
    def expires_at(self) -> datetime: ...
    @property
    def context(self) -> str: ...


@dataclass(frozen=True)
class PushOccurrence:
    """What is due and why, for an iPhone that shows details."""

    id: UUID
    published_at: datetime
    expires_at: datetime
    title: str = DISCREET_TITLE
    body: str = DISCREET_BODY


def _shows_details(device: sqlite3.Row) -> bool:
    # The column is missing until a registration saved before this setting is next updated.
    return bool(dict(device).get("details"))


class PushReminders:
    def __init__(
        self,
        database: Path,
        owner: str,
        provider: ExpoPush,
        check_ins: MoodReminderService,
        todos: TodoReminderService,
        recurring: RecurringReminderService,
        sessions: SessionReminderService,
        *,
        enabled: bool,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.database = database
        self.owner = owner
        self.provider = provider
        self.check_ins = check_ins
        self.todos = todos
        self.recurring = recurring
        self.sessions = sessions
        self.enabled = enabled
        self.now = now or (lambda: datetime.now(UTC))

    @contextmanager
    def _db(self) -> Iterator[sqlite3.Connection]:
        try:
            if self.database.is_symlink():
                raise ActionStorageError("Could not access push reminder storage")
            with closing(sqlite3.connect(self.database)) as db, db:
                db.row_factory = sqlite3.Row
                yield db
        except sqlite3.Error as error:
            raise ActionStorageError("Could not access push reminder storage") from error

    def _prepare(self) -> None:
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS devices (
                    installation TEXT PRIMARY KEY, owner TEXT NOT NULL, token TEXT NOT NULL UNIQUE,
                    generation TEXT NOT NULL, registered_at REAL NOT NULL, expires_at REAL NOT NULL,
                    details INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS devices_owner_idx ON devices (owner);
                CREATE TABLE IF NOT EXISTS deliveries (
                    installation TEXT NOT NULL, reminder TEXT NOT NULL, owner TEXT NOT NULL,
                    generation TEXT NOT NULL, expires_at REAL NOT NULL, next_at REAL NOT NULL,
                    status TEXT NOT NULL, attempts INTEGER NOT NULL, ticket TEXT,
                    PRIMARY KEY (installation, reminder, owner)
                );
                CREATE INDEX IF NOT EXISTS deliveries_owner_idx ON deliveries (owner, status);
            """)
            # Registrations saved before this setting existed.
            db.execute("BEGIN IMMEDIATE")
            columns = {column["name"] for column in db.execute("PRAGMA table_info(devices)")}
            if "details" not in columns:
                db.execute("ALTER TABLE devices ADD COLUMN details INTEGER NOT NULL DEFAULT 0")

    def _device(self, installation: UUID) -> sqlite3.Row | None:
        if not self.enabled or not self.database.is_file():
            return None
        with self._db() as db:
            return db.execute(
                "SELECT * FROM devices WHERE owner = ? AND installation = ? AND expires_at > ?",
                (self.owner, str(installation), self.now().timestamp()),
            ).fetchone()

    def registered(self, installation: UUID) -> bool:
        return self._device(installation) is not None

    def shows_details(self, installation: UUID) -> bool:
        device = self._device(installation)
        return device is not None and _shows_details(device)

    def set_details(self, installation: UUID, enabled: bool) -> None:
        """Belongs to one iPhone, and ends with its registration."""
        if self._device(installation) is None:
            return
        self._prepare()
        with self._db() as db:
            db.execute(
                "UPDATE devices SET details = ? WHERE owner = ? AND installation = ?",
                (enabled, self.owner, str(installation)),
            )

    def register(self, installation: UUID, token: str, *, renew_only: bool = False) -> None:
        if not TOKEN_PATTERN.fullmatch(token):
            raise ActionValidationError("Invalid iOS push token", reason="invalid_push_token")
        if renew_only and not self.database.is_file():
            return
        self.database.parent.mkdir(parents=True, exist_ok=True)
        self._prepare()
        now = self.now()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("DELETE FROM devices WHERE expires_at <= ?", (now.timestamp(),))
            if (
                renew_only
                and not db.execute(
                    "SELECT 1 FROM devices WHERE owner = ? AND installation = ?",
                    (self.owner, str(installation)),
                ).fetchone()
            ):
                return
            # The same installation or token can only belong to one workspace on this service.
            db.execute(
                "DELETE FROM devices WHERE (installation = ? OR token = ?) "
                "AND NOT (installation = ? AND owner = ?)",
                (str(installation), token, str(installation), self.owner),
            )
            count = db.execute(
                "SELECT COUNT(*) FROM devices WHERE owner = ? AND installation != ?",
                (self.owner, str(installation)),
            ).fetchone()[0]
            if count >= MAX_DEVICES:
                raise ActionValidationError("Too many push devices", reason="push_device_limit")
            db.execute(
                """
                INSERT INTO devices
                    (installation, owner, token, generation, registered_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(installation) DO UPDATE SET
                    token = excluded.token,
                    generation = CASE WHEN token = excluded.token THEN generation
                                      ELSE excluded.generation END,
                    expires_at = excluded.expires_at
                """,
                (
                    str(installation),
                    self.owner,
                    token,
                    str(uuid4()),
                    now.timestamp(),
                    (now + REGISTRATION_TTL).timestamp(),
                ),
            )

    def unregister(self, installation: UUID) -> None:
        if self.database.is_file():
            with self._db() as db:
                db.execute(
                    "DELETE FROM devices WHERE owner = ? AND installation = ?",
                    (self.owner, str(installation)),
                )

    def _ready(self) -> Iterator[PushOccurrence]:
        for card in self.check_ins.feed().reminders:
            yield PushOccurrence(
                card.id,
                card.published_at,
                local_day_expiry(card.local_date, ZoneInfo(card.time_zone)),
                # The prepared text can mention how someone has been, so it stays inside Moodi.
                title="Time for your check-in",
                body=NEUTRAL_CARD,
            )
        cards: list[tuple[PushCard, str | None]] = [
            *((card, card.title) for card in self.todos.feed()),
            *(
                (card, None if is_sensitive(card.text) else card.text)
                for _, card in self.recurring.feed()
            ),
        ]
        session = self.sessions.card()
        if session:
            cards.append((session, session.text))
        for card, name in cards:
            if card.published_at:
                item = PushOccurrence(card.id, card.published_at, card.expires_at)
                yield replace(item, title=name, body=card.context) if name else item

    def tick(self) -> None:
        if not self.enabled or not self.database.is_file():
            return
        now = self.now()
        with self._db() as db:
            db.execute(
                "DELETE FROM deliveries WHERE owner = ? AND expires_at < ?",
                (self.owner, (now - HISTORY_TTL).timestamp()),
            )
            devices = db.execute(
                "SELECT * FROM devices WHERE owner = ? AND expires_at > ?",
                (self.owner, now.timestamp()),
            ).fetchall()
        self._check_receipts(now)
        if not devices:
            return
        for item in self._ready():
            deadline = min(item.expires_at, item.published_at + DELIVERY_WINDOW)
            if not item.published_at <= now < deadline:
                continue
            for device in devices:
                if device["registered_at"] <= item.published_at.timestamp():
                    self._deliver(device, item, now, deadline)

    def _deliver(
        self, device: sqlite3.Row, item: PushOccurrence, now: datetime, deadline: datetime
    ) -> None:
        installation, generation = device["installation"], device["generation"]
        key = (installation, str(item.id), self.owner)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            active = db.execute(
                "SELECT * FROM devices WHERE installation = ? AND owner = ? "
                "AND generation = ? AND expires_at > ?",
                (installation, self.owner, generation, now.timestamp()),
            ).fetchone()
            if not active:
                return
            claimed = db.execute(
                """
                INSERT INTO deliveries VALUES (?, ?, ?, ?, ?, ?, 'claimed', 1, NULL)
                ON CONFLICT(installation, reminder, owner) DO UPDATE SET
                    generation = excluded.generation, status = 'claimed', attempts = attempts + 1
                WHERE status = 'retry' AND next_at <= excluded.next_at AND attempts < 3
                RETURNING attempts
                """,
                (*key, generation, item.expires_at.timestamp(), now.timestamp()),
            ).fetchone()
        if not claimed:
            return
        # The user can complete or reschedule the occurrence between publication and delivery.
        ready = None
        if self.now() < deadline:
            ready = next(
                (
                    candidate
                    for candidate in self._ready()
                    if candidate.id == item.id and candidate.published_at == item.published_at
                ),
                None,
            )
        if ready is None:
            with self._db() as db:
                db.execute(
                    "DELETE FROM deliveries WHERE installation = ? AND reminder = ? AND owner = ?",
                    key,
                )
            return
        result = self.provider.send(
            device["token"],
            item.id,
            int(item.expires_at.timestamp()),
            title=ready.title if _shows_details(active) else DISCREET_TITLE,
            body=ready.body if _shows_details(active) else DISCREET_BODY,
        )
        delay = RECEIPT_DELAY if result.ticket else timedelta(seconds=30 * claimed["attempts"])
        next_at = now + delay
        status = (
            "failed"
            if result.status == "retry" and (next_at >= deadline or claimed["attempts"] >= 3)
            else result.status
        )
        with self._db() as db:
            db.execute(
                "UPDATE deliveries SET status = ?, ticket = ?, next_at = ? "
                "WHERE installation = ? AND reminder = ? AND owner = ?",
                (status, result.ticket, next_at.timestamp(), *key),
            )
            if result.status == "invalid_token":
                self._drop_device(db, installation, generation)
        logger.info("event=reminder_push_result reminder_id=%s status=%s", item.id, status)

    def _drop_device(self, db: sqlite3.Connection, installation: str, generation: str) -> None:
        db.execute(
            "DELETE FROM devices WHERE installation = ? AND owner = ? AND generation = ?",
            (installation, self.owner, generation),
        )

    def _check_receipts(self, now: datetime) -> None:
        with self._db() as db:
            expired = (now - RECEIPT_TTL).timestamp()
            db.execute(
                "UPDATE deliveries SET status = 'unknown', ticket = NULL "
                "WHERE owner = ? AND status = 'accepted' AND expires_at < ?",
                (self.owner, expired),
            )
            pending = db.execute(
                "SELECT installation, generation, ticket FROM deliveries "
                "WHERE owner = ? AND status = 'accepted' AND next_at <= ? "
                "ORDER BY next_at LIMIT 100",
                (self.owner, now.timestamp()),
            ).fetchall()
        if not pending:
            return
        receipts = self.provider.receipts([row["ticket"] for row in pending])
        with self._db() as db:
            for row in pending:
                ticket = row["ticket"]
                if ticket in receipts:
                    if receipts[ticket]:
                        self._drop_device(db, row["installation"], row["generation"])
                    db.execute(
                        "UPDATE deliveries SET status = 'received', ticket = NULL "
                        "WHERE owner = ? AND ticket = ?",
                        (self.owner, ticket),
                    )
                else:
                    db.execute(
                        "UPDATE deliveries SET next_at = ? WHERE owner = ? AND ticket = ?",
                        ((now + timedelta(minutes=5)).timestamp(), self.owner, ticket),
                    )
