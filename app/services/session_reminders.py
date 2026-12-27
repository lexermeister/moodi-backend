from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Lock
from types import EllipsisType
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.schemas.private_history import Schedule
from app.schemas.reminders import SessionAppointment, SessionReminderCard, SessionReminderSettings
from app.services.actions import ActionConflictError, ActionService, ActionStorageError
from app.services.reminder_context import ReminderContextService
from app.services.reminder_scheduler import DELIVERY_WINDOW, scheduled_instant


class SessionReminderService:
    """Persist the next appointment and its preparation reminder together."""

    def __init__(
        self,
        actions: ActionService,
        context: ReminderContextService,
        *,
        enabled: bool,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.actions = actions
        self.context = context
        self.enabled = enabled
        self.path = actions.root / "session-reminder.json"
        self.lock = Lock()
        self.now = now or (lambda: datetime.now(UTC))

    def load(self) -> SessionReminderSettings:
        if self.path.is_symlink():
            raise ActionStorageError("Invalid session reminder storage")
        if not self.path.is_file():
            return SessionReminderSettings()
        return self.actions._load_model(
            self.path, SessionReminderSettings, "Failed to load the session reminder"
        )

    def save_appointment(
        self,
        appointment: SessionAppointment | Schedule,
        *,
        expected: SessionAppointment | None | EllipsisType = ...,
    ) -> SessionReminderSettings:
        """Save the appointment. With `expected`, only while that is still the one it replaces."""
        with self.lock:
            current = self.load()
            previous = current.appointment
            if isinstance(appointment, Schedule) and not isinstance(
                appointment, SessionAppointment
            ):
                if previous is None:
                    return current
                appointment = SessionAppointment(
                    **appointment.model_dump(), time_zone=previous.time_zone
                )
            if appointment == previous:
                return current
            if expected is not ... and expected != previous:
                raise ActionConflictError("The next session changed. Check it and try again.")
            updated = current.model_copy(
                update={
                    "appointment": appointment,
                    "id": uuid4(),
                    "published_at": None,
                    "eligible_from": self.now(),
                }
            )
            self.actions._atomic_write(self.path, updated.model_dump(mode="json"))
            return updated

    def update(self, enabled: bool, lead_hours: int) -> SessionReminderSettings:
        with self.lock:
            current = self.load()
            if enabled and not self.enabled:
                raise ActionConflictError("Session reminders are currently unavailable.")
            changes = {"enabled": enabled, "lead_hours": lead_hours}
            if lead_hours != current.lead_hours:
                changes.update(id=uuid4() if current.appointment else None, published_at=None)
            if enabled and (not current.enabled or lead_hours != current.lead_hours):
                changes["eligible_from"] = self.now()
            updated = current.model_copy(update=changes)
            self.actions._atomic_write(self.path, updated.model_dump(mode="json"))
            return updated

    def target_ids(self) -> list[UUID]:
        if not self.enabled:
            return []
        current = self.load()
        return [current.id] if current.id and current.enabled else []

    @staticmethod
    def starts_at(current: SessionReminderSettings) -> datetime | None:
        appointment = current.appointment
        if appointment:
            return scheduled_instant(
                appointment.date, appointment.time, ZoneInfo(appointment.time_zone)
            )
        return None

    def _deadline(
        self, current: SessionReminderSettings, target_id: UUID, now: datetime
    ) -> datetime | None:
        """When publishing has to happen by, or None if this reminder is not due now."""
        if not self.eligible(current) or target_id != current.id or current.published_at:
            return None
        starts = self.starts_at(current)
        if starts is None:
            return None
        due = starts - timedelta(hours=current.lead_hours)
        if current.eligible_from:
            due = max(due, current.eligible_from)
        deadline = min(due + DELIVERY_WINDOW, starts)
        return deadline if due <= now < deadline else None

    def run(self, target_id: UUID) -> None:
        now = self.now()
        current = self.load()
        deadline = self._deadline(current, target_id, now)
        if deadline is None or current.appointment is None:
            return
        # Never hold the lock during a provider request. Saving an appointment needs it.
        self.context.prepare_session(
            target_id,
            now,
            ZoneInfo(current.appointment.time_zone),
            deadline - now,
            lambda: self.load().id == target_id,
        )
        with self.lock:
            current, now = self.load(), self.now()
            if self._deadline(current, target_id, now):
                published = current.model_copy(update={"published_at": now})
                self.actions._atomic_write(self.path, published.model_dump(mode="json"))

    def eligible(self, current: SessionReminderSettings) -> bool:
        return self.enabled and current.enabled and self.actions.reminder_preferences().sessions

    def card(self) -> SessionReminderCard | None:
        current = self.load()
        if not self.eligible(current) or current.id is None or current.published_at is None:
            return None
        starts, now = self.starts_at(current), self.now()
        if current.appointment is None or starts is None or now >= starts:
            return None
        zone = ZoneInfo(current.appointment.time_zone)
        days = (current.appointment.date - now.astimezone(zone).date()).days
        when = {0: "today", 1: "tomorrow"}.get(days, f"in {days} days")
        return SessionReminderCard(
            id=current.id,
            text=f"Your next session is {when}.",
            context=self.context.session_context(current.id, now, zone),
            expires_at=starts,
            published_at=current.published_at,
        )
