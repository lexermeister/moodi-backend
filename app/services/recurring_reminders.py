from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import ActivityAction, PracticeAction
from app.schemas.reminders import (
    PublishedRecurringReminder,
    RecurringActionKind,
    RecurringReminderCard,
    RecurringReminderRecord,
    RecurringReminderSettings,
    RecurringReminderUpdate,
    reminder_id_for_day,
)
from app.services.action_schedule import alert_occurrence
from app.services.actions import ActionError, ActionNotFoundError, ActionService, ActionStorageError
from app.services.activity_attempts import ActivityAttemptError, ActivityAttemptService
from app.services.practice_attempts import PracticeAttemptError, PracticeAttemptService
from app.services.reminder_context import ReminderContextService
from app.services.reminder_scheduler import (
    DELIVERY_WINDOW,
    ReminderSchedule,
    ReminderWindow,
    cadence_weekdays,
)

logger = get_logger("services.recurring_reminders")
type RecurringAction = ActivityAction | PracticeAction
type RecurringOccurrence = tuple[PublishedRecurringReminder | None, date, ReminderWindow, str]


class RecurringReminderService:
    def __init__(
        self,
        actions: ActionService,
        activities: ActivityAttemptService,
        practices: PracticeAttemptService,
        context: ReminderContextService,
        *,
        enabled: bool,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.actions = actions
        self.activities = activities
        self.practices = practices
        self.context = context
        self.enabled = enabled
        self.now = now or (lambda: datetime.now(UTC))

    def configurable_actions(self) -> list[RecurringAction]:
        return [
            action
            for action in self.actions.list_actions()
            if isinstance(action, (ActivityAction, PracticeAction))
            and action.state == "active"
            and self.actions.action_is_confirmed(action)
        ]

    def target_ids(self) -> Iterable[UUID]:
        if not self.enabled or not self.actions.reminder_preferences().actions:
            return ()
        return (
            action.id
            for action in self.actions.list_actions()
            if isinstance(action, (ActivityAction, PracticeAction)) and action.state == "active"
        )

    def settings(
        self, action_id: UUID, record: RecurringReminderRecord | None
    ) -> RecurringReminderSettings:
        action = self.actions.load_recurring_action(action_id)
        confirmed = self.actions.action_is_confirmed(action)
        return RecurringReminderSettings(
            available=self.enabled and action.state == "active" and confirmed,
            confirmed=confirmed,
            category_enabled=self.actions.reminder_preferences().actions,
            revision=record.revision if record else 0,
            reminder=record.rule if record else None,
        )

    def update(self, action_id: UUID, update: RecurringReminderUpdate) -> RecurringReminderSettings:
        record = self.actions.update_recurring_reminder(action_id, update, available=self.enabled)
        return self.settings(action_id, record)

    def _occurrence(self, action: RecurringAction, now: datetime) -> RecurringOccurrence | None:
        if (
            not self.enabled
            or action.state != "active"
            or not self.actions.reminder_preferences().actions
            or not self.actions.action_is_confirmed(action)
        ):
            return None
        schedule = action.schedule
        if schedule and schedule.alert != "legacy":
            occurrence = alert_occurrence(schedule, now)
            if occurrence is None:
                return None
            day, window = occurrence
            zone = schedule.time_zone
            if schedule.alert == "custom" and schedule.date is None and schedule.custom:
                zone = schedule.custom.time_zone
            return action.schedule_publication, day, window, zone
        record = self.actions.load_recurring_reminder(action.id)
        if record is None or record.rule.state != "enabled":
            return None
        rule = record.rule
        zone = ZoneInfo(rule.time_zone)
        day = now.astimezone(zone).date()
        weekdays = cadence_weekdays(rule.cadence, rule.weekly_weekday)
        schedule = ReminderSchedule(weekdays, None, rule.time, zone, None, None)
        window = schedule.window(day) if schedule.includes(day) else None
        return (
            (record.published, day, window, rule.time_zone)
            if window and window.scheduled_at <= now < window.expires_at
            else None
        )

    def _logged(self, action: RecurringAction, day: date, zone: ZoneInfo) -> bool:
        try:
            if isinstance(action, ActivityAction):
                attempts = self.activities.list_attempts(action.id)
            else:
                attempts = self.practices.list_attempts(action.id)
        except (ActivityAttemptError, PracticeAttemptError) as error:
            raise ActionStorageError("Could not check recent action progress") from error
        return any(
            item.status == "confirmed"
            and (item.relevant_date or item.created_at.astimezone(zone).date()) == day
            for item in attempts
        )

    def _due(self, action: RecurringAction, now: datetime) -> RecurringOccurrence | None:
        """The occurrence to publish now. Logged progress and a published day clear it."""
        occurrence = self._occurrence(action, now)
        if occurrence is None:
            return None
        published, day, window, zone = occurrence
        if (
            now >= window.deadline(DELIVERY_WINDOW)
            or (published is not None and published.local_date == day)
            or self._logged(action, day, ZoneInfo(zone))
        ):
            return None
        return occurrence

    def run(self, target_id: UUID) -> None:
        try:
            action = self.actions.load_recurring_action(target_id)
        except ActionNotFoundError:
            return
        now = self.now()
        due = self._due(action, now)
        if due is None:
            return
        _, day, window, _ = due
        self.context.prepare_action(
            action, reminder_id_for_day(action.id, day), window.deadline(DELIVERY_WINDOW) - now
        )
        # Progress can be logged while the sentence is prepared. The publish methods below also
        # refuse an action or rule that changed.
        now = self.now()
        occurrence = self._due(action, now)
        if occurrence != due:
            return
        published, day, window, _ = occurrence
        if action.schedule and action.schedule.alert != "legacy":
            self.actions.publish_action_schedule(
                action,
                PublishedRecurringReminder(
                    local_date=day, published_at=now, scheduled_at=window.scheduled_at
                ),
            )
            return
        record = self.actions.load_recurring_reminder(action.id)
        if (
            record is None
            or record.published != published
            or self._occurrence(action, now) != occurrence
        ):
            return
        updated = record.model_copy(
            update={"published": PublishedRecurringReminder(local_date=day, published_at=now)}
        )
        if self.actions.publish_recurring_reminder(action, record, updated):
            logger.info("event=recurring_reminder_published action_id=%s", action.id)

    def card(self, action: RecurringAction, now: datetime) -> RecurringReminderCard | None:
        occurrence = self._occurrence(action, now)
        if occurrence is None:
            return None
        published, day, window, zone = occurrence
        if (
            published is None
            or published.local_date != day
            or (
                published.scheduled_at is not None and published.scheduled_at != window.scheduled_at
            )
            or now < published.published_at
            or self._logged(action, day, ZoneInfo(zone))
        ):
            return None
        reminder_id = reminder_id_for_day(action.id, day)
        return RecurringReminderCard(
            id=reminder_id,
            action_id=action.id,
            context=self.context.action_context(action, reminder_id),
            text=(
                action.settings.agreed_activity
                if isinstance(action, ActivityAction)
                else action.settings.technique
            )
            or action.settings.exact_task,
            expires_at=window.expires_at,
            published_at=published.published_at,
            local_date=day,
            time_zone=zone,
        )

    def feed(self) -> list[tuple[RecurringActionKind, RecurringReminderCard]]:
        now = self.now()
        cards: list[tuple[RecurringActionKind, RecurringReminderCard]] = []
        for target in self.target_ids():
            try:
                action = self.actions.load_recurring_action(target)
                if card := self.card(action, now):
                    cards.append(
                        ("activity" if isinstance(action, ActivityAction) else "practice", card)
                    )
            except ActionNotFoundError:
                continue
            except ActionError as error:
                logger.warning(
                    "event=recurring_reminder_read_failed error_type=%s", type(error).__name__
                )
        return cards
