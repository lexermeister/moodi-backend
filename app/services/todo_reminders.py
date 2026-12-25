from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import TodoAction
from app.schemas.reminders import TodoReminderCard, TodoReminderSettings, TodoReminderUpdate
from app.services.action_schedule import one_off_alert
from app.services.actions import ActionNotFoundError, ActionService
from app.services.reminder_scheduler import one_off_window

logger = get_logger("services.todo_reminders")


class TodoReminderService:
    def __init__(
        self, actions: ActionService, *, enabled: bool, now: Callable[[], datetime] | None = None
    ) -> None:
        self.actions = actions
        self.enabled = enabled
        self.now = now or (lambda: datetime.now(UTC))

    def target_ids(self) -> Iterable[UUID]:
        if not self.enabled or not self.actions.reminder_preferences().actions:
            return ()
        return (
            action.id
            for action in self.actions.list_actions()
            if isinstance(action, TodoAction)
            and not action.completed_at
            and action.reminder
            and action.reminder.state == "enabled"
            and action.reminder.published_at is None
        )

    def run(self, target_id: UUID) -> None:
        if not self.enabled:
            return
        try:
            reminder = self.actions.publish_todo_reminder(target_id, self.now())
        except ActionNotFoundError:
            return
        if reminder:
            logger.info("event=todo_reminder_published reminder_id=%s", reminder.id)

    def configurable_todos(self) -> list[TodoAction]:
        return [
            action
            for action in self.actions.list_actions()
            if isinstance(action, TodoAction)
            and action.completed_at is None
            and self.actions.action_is_confirmed(action)
        ]

    def settings(self, action: TodoAction) -> TodoReminderSettings:
        return TodoReminderSettings(
            available=self.enabled,
            confirmed=self.actions.action_is_confirmed(action),
            category_enabled=self.actions.reminder_preferences().actions,
            revision=action.revision,
            reminder=action.reminder,
        )

    def update(self, action_id: UUID, payload: TodoReminderUpdate) -> TodoReminderSettings:
        return self.settings(
            self.actions.update_todo_reminder(
                action_id, payload, available=self.enabled, now=self.now()
            )
        )

    def card(self, action: TodoAction, now: datetime) -> TodoReminderCard | None:
        rule = action.reminder
        if (
            not self.enabled
            or action.completed_at
            or rule is None
            or rule.state != "enabled"
            or rule.published_at is None
            or now < rule.published_at
            or not self.actions.reminder_preferences().actions
            or not self.actions.action_is_confirmed(action)
        ):
            return None
        window = (
            one_off_alert(action.schedule)
            if action.schedule
            else one_off_window(rule.date, rule.time, ZoneInfo(rule.time_zone))
        )
        if window is None or now >= window.expires_at:
            return None
        return TodoReminderCard(
            id=rule.id,
            action_id=action.id,
            text=action.title or action.settings.exact_task,
            title=action.title,
            expires_at=window.expires_at,
            published_at=rule.published_at,
        )

    def feed(self) -> list[TodoReminderCard]:
        if not self.enabled or not self.actions.reminder_preferences().actions:
            return []
        now = self.now()
        return [
            card
            for action in self.actions.list_actions()
            if isinstance(action, TodoAction) and (card := self.card(action, now))
        ]
