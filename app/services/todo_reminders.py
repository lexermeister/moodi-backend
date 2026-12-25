from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import TodoAction
from app.schemas.reminders import (
    TodoReminder,
    TodoReminderCard,
    TodoReminderSettings,
    TodoReminderUpdate,
    reminder_id_for_day,
)
from app.services.action_schedule import alert_occurrence, one_off_alert
from app.services.actions import ActionNotFoundError, ActionService
from app.services.reminder_context import ReminderContextService
from app.services.reminder_scheduler import DELIVERY_WINDOW, ReminderWindow, one_off_window

logger = get_logger("services.todo_reminders")


class TodoReminderService:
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
        self.now = now or (lambda: datetime.now(UTC))

    def target_ids(self) -> Iterable[UUID]:
        if not self.enabled or not self.actions.reminder_preferences().actions:
            return ()
        return (
            action.id
            for action in self.actions.list_actions()
            if isinstance(action, TodoAction)
            and not action.completed_at
            and (
                (
                    action.schedule
                    and action.schedule.repeat
                    and action.schedule.alert not in ("off", "legacy")
                )
                or (
                    action.reminder
                    and action.reminder.state == "enabled"
                    and action.reminder.published_at is None
                )
            )
        )

    def _due(self, action: TodoAction, now: datetime) -> tuple[UUID, datetime] | None:
        """The reminder and deadline that publishing would accept at this moment."""
        if (
            action.completed_at
            or not self.actions.reminder_preferences().actions
            or not self.actions.action_is_confirmed(action)
        ):
            return None
        if action.schedule and action.schedule.repeat:
            occurrence = alert_occurrence(action.schedule, now)
            if occurrence is None:
                return None
            day, window = occurrence
            published = action.schedule_publication
            if (published and published.local_date == day) or any(
                entry.local_date == day for entry in action.occurrence_completions
            ):
                return None
            reminder_id = reminder_id_for_day(action.id, day)
        else:
            rule = action.reminder
            if rule is None or rule.state != "enabled" or rule.published_at:
                return None
            window = self._one_off_window(action, rule)
            reminder_id = rule.id
        if window is None or now < window.scheduled_at:
            return None
        deadline = window.deadline(DELIVERY_WINDOW)
        return (reminder_id, deadline) if now < deadline else None

    @staticmethod
    def _one_off_window(action: TodoAction, rule: TodoReminder) -> ReminderWindow | None:
        return (
            one_off_alert(action.schedule)
            if action.schedule
            else one_off_window(rule.date, rule.time, ZoneInfo(rule.time_zone))
        )

    def run(self, target_id: UUID) -> None:
        if not self.enabled:
            return
        try:
            action = self.actions.load_todo(target_id)
            now = self.now()
            if due := self._due(action, now):
                reminder_id, deadline = due
                self.context.prepare_action(action, reminder_id, deadline - now)
            # Publishing reads the to-do again, so a change made meanwhile still wins.
            if action.schedule and action.schedule.repeat:
                self.actions.publish_todo_occurrence(target_id, self.now())
                return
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
        if action.schedule and action.schedule.repeat:
            return self._recurring_card(action, now)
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
        window = self._one_off_window(action, rule)
        if window is None or now >= window.expires_at:
            return None
        return TodoReminderCard(
            id=rule.id,
            action_id=action.id,
            text=action.title or action.settings.exact_task,
            context=self.context.action_context(action, rule.id),
            title=action.title,
            expires_at=window.expires_at,
            published_at=rule.published_at,
        )

    def _recurring_card(self, action: TodoAction, now: datetime) -> TodoReminderCard | None:
        schedule = action.schedule
        published = action.schedule_publication
        if (
            not self.enabled
            or not schedule
            or not published
            or action.completed_at
            or not self.actions.reminder_preferences().actions
            or not self.actions.action_is_confirmed(action)
        ):
            return None
        occurrence = alert_occurrence(schedule, now)
        if occurrence is None:
            return None
        day, window = occurrence
        if (
            published.local_date != day
            or published.scheduled_at != window.scheduled_at
            or now < published.published_at
            or any(entry.local_date == day for entry in action.occurrence_completions)
        ):
            return None
        reminder_id = reminder_id_for_day(action.id, day)
        return TodoReminderCard(
            id=reminder_id,
            action_id=action.id,
            title=action.title,
            text=action.title or action.settings.exact_task,
            context=self.context.action_context(action, reminder_id),
            local_date=day,
            time_zone=schedule.time_zone,
            published_at=published.published_at,
            expires_at=window.expires_at,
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
