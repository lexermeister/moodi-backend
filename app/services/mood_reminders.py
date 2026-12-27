from collections.abc import Callable, Iterable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import MoodAction, MoodEntry
from app.schemas.mood_preparation import MoodPreparation
from app.schemas.mood_reminders import (
    MAX_REMINDER_ATTEMPTS,
    LegacyMoodReminderOccurrence,
    MoodReminderCard,
    MoodReminderDecision,
    MoodReminderFeed,
    MoodReminderOccurrence,
    MoodReminderReason,
    MoodReminderRun,
    MoodReminderStatus,
    MoodSchedulePreview,
    StoredMoodReminder,
    mood_reminder_id,
)
from app.services.actions import ActionConflictError, ActionNotFoundError, ActionService
from app.services.mood_preparation import (
    LOOK_FOR_REASON,
    NEUTRAL_CARD,
    REASON_FEEDBACK,
    UNPROVEN,
    MoodPreparationService,
    OverlookedReasonError,
)
from app.services.mood_schedule import reminder_schedule
from app.services.reminder_scheduler import DELIVERY_WINDOW, ReminderWindow
from app.services.transcription import MoodPreparationProviderError

logger = get_logger("services.mood_reminders")
CLAIM_LEASE = timedelta(seconds=90)


class MoodReminderExpiredError(Exception):
    """The check-in associated with the reminder can no longer be opened."""


class MoodReminderService:
    def __init__(
        self,
        actions: ActionService,
        preparation: MoodPreparationService,
        *,
        enabled: bool,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.actions = actions
        self.preparation = preparation
        self.enabled = enabled
        self.now = now or (lambda: datetime.now(UTC))
        self.prompt = (
            Path(__file__).resolve().parents[1] / "prompts" / "mood_reminder_v2.txt"
        ).read_text(encoding="utf-8")
        self.run_lock = Lock()
        self._swept: dict[UUID, tuple[int, date]] = {}

    @staticmethod
    def scheduled_day(action: MoodAction, now: datetime) -> date | None:
        settings = action.settings
        schedule = reminder_schedule(action)
        if (
            action.state != "active"
            or not action.reminders_enabled
            or settings.configuration.input_kind != "numeric_0_10"
            or schedule is None
        ):
            return None
        day = now.astimezone(schedule.zone).date()
        return day if schedule.includes(day) else None

    @staticmethod
    def _card_schedule_changed(
        occurrence: StoredMoodReminder, action: MoodAction, window: ReminderWindow
    ) -> bool:
        if isinstance(occurrence, LegacyMoodReminderOccurrence):
            # Old cards have no schedule snapshot. A subsequent schedule edit stamps the action.
            return bool(action.reminder_schedule_revision) or (
                occurrence.card is not None
                and occurrence.card.time_zone != action.settings.preferred_time_zone
            )
        return (
            occurrence.action_revision < action.reminder_schedule_revision
            or occurrence.scheduled_at != window.scheduled_at
            or occurrence.time_zone != action.settings.preferred_time_zone
        )

    def _can_reclaim(
        self, occurrence: StoredMoodReminder | None, action: MoodAction, window: ReminderWindow
    ) -> bool:
        if occurrence is None:
            return True
        if occurrence.card:
            if not self._card_schedule_changed(occurrence, action, window):
                return False
            try:
                entry = self.actions.load_entry(action.id, occurrence.card.entry_id)
            except ActionNotFoundError:
                return False
            return entry.status == "draft" and entry.prepared_only
        if isinstance(occurrence, LegacyMoodReminderOccurrence):
            return False
        return occurrence.status == "pending" or (
            occurrence.status == "cancelled"
            and occurrence.reason in ("schedule_changed", "window_ended")
            and occurrence.action_revision != action.revision
            and occurrence.provider_attempts < MAX_REMINDER_ATTEMPTS
        )

    def schedule_preview(self, action: MoodAction) -> MoodSchedulePreview:
        settings = action.settings
        result = MoodSchedulePreview(
            action=action,
            reminder_service_available=self.enabled,
            next_reminder_state="no_future_occurrence",
        )
        if action.state != "active":
            return result
        if action.schedule and not self.actions.action_is_confirmed(action):
            return result.model_copy(update={"next_reminder_state": "off"})
        if settings.configuration.input_kind != "numeric_0_10":
            return result.model_copy(update={"next_reminder_state": "unsupported"})
        schedule = reminder_schedule(action)
        if schedule is None:
            return result.model_copy(update={"next_reminder_state": "needs_schedule"})
        if not action.reminders_enabled or not self.actions.reminder_preferences().check_ins:
            return result.model_copy(update={"next_reminder_state": "off"})
        if not self.enabled:
            return result.model_copy(update={"next_reminder_state": "unavailable"})

        now = self.now()
        today = now.astimezone(schedule.zone).date()
        confirmed_days = {
            entry.values.relevant_date
            for entry in self.actions.list_entries(action.id)
            if entry.status == "confirmed"
        }
        for day in schedule.dates_from(today):
            if day in confirmed_days:
                continue
            occurrence = self.actions.load_mood_reminder(
                action.id, mood_reminder_id(action.id, day)
            )
            window = schedule.window(day)
            if window is None or not self._can_reclaim(occurrence, action, window):
                continue
            instant = window.scheduled_at
            deadline = window.deadline(DELIVERY_WINDOW)
            forced = False
            if isinstance(occurrence, MoodReminderOccurrence) and occurrence.status == "pending":
                if occurrence.action_revision == action.revision:
                    deadline = occurrence.generation_deadline
                    forced = occurrence.forced and day == today
                    if day == today and self._invalid_reason(action, occurrence, now):
                        deadline = now
                    if occurrence.provider_attempts >= MAX_REMINDER_ATTEMPTS and (
                        occurrence.claimed_at is None or now - occurrence.claimed_at >= CLAIM_LEASE
                    ):
                        deadline = now
                elif occurrence.provider_attempts >= MAX_REMINDER_ATTEMPTS:
                    deadline = now
            if now < deadline:
                return result.model_copy(
                    update={
                        "next_reminder_state": "due" if forced or instant <= now else "scheduled",
                        "next_reminder_at": instant,
                    }
                )
        return result

    def target_ids(self) -> Iterable[UUID]:
        return (action.id for action in self.actions.reminder_actions())

    def run(self, action_id: UUID, *, force: bool = False) -> MoodReminderRun:
        if not self.enabled or not self.actions.reminder_preferences().check_ins:
            return MoodReminderRun(status="ineligible")
        if not self.run_lock.acquire(blocking=False):
            return MoodReminderRun(status="pending")
        try:
            return self._run(action_id, force=force)
        finally:
            self.run_lock.release()

    def _run(self, action_id: UUID, *, force: bool) -> MoodReminderRun:
        action = self.actions.load_action(action_id)
        if not isinstance(action, MoodAction) or (
            action.schedule and not self.actions.action_is_confirmed(action)
        ):
            return MoodReminderRun(status="ineligible")
        now = self.now()
        self._sweep(action, now)
        day = self.scheduled_day(action, now)
        if day is None:
            return MoodReminderRun(status="ineligible")
        reminder_id = mood_reminder_id(action.id, day)
        previous = self.actions.load_mood_reminder(action.id, reminder_id)
        if isinstance(previous, MoodReminderOccurrence) and previous.status == "pending":
            reason = self._invalid_reason(action, previous, now)
            if reason:
                self._cancel(previous, reason, now)
                previous = self.actions.load_mood_reminder(action.id, reminder_id)
        schedule = reminder_schedule(action)
        assert schedule is not None
        window = schedule.window(day)
        if window is None:
            return MoodReminderRun(status="ineligible")
        if not self._can_reclaim(previous, action, window):
            assert previous is not None
            return self._result(action, previous, reminder_id, now)
        if self.actions.mood_day_complete(action.id, day):
            return MoodReminderRun(status="ineligible")

        if isinstance(previous, MoodReminderOccurrence) and previous.status == "pending":
            if not force and not previous.forced and now < previous.scheduled_at:
                return MoodReminderRun(status="ineligible")
            if previous.claimed_at and now - previous.claimed_at < CLAIM_LEASE:
                return MoodReminderRun(status="pending", reminder_id=reminder_id)
            if previous.provider_attempts >= MAX_REMINDER_ATTEMPTS:
                result = self._finish(action, previous, "failed", "attempts_exhausted")
                self._release(previous)
                return result
            claim = previous.model_copy(
                update={"claim_id": uuid4(), "claimed_at": now, "preparation_generation_id": None}
            )
        else:
            deadline = window.deadline(DELIVERY_WINDOW, forced_at=now if force else None)
            if not force and not window.scheduled_at <= now < deadline:
                return MoodReminderRun(status="ineligible")
            claim = MoodReminderOccurrence(
                id=reminder_id,
                action_id=action.id,
                local_date=day,
                time_zone=action.settings.preferred_time_zone,
                action_revision=action.revision,
                scheduled_at=window.scheduled_at,
                generation_deadline=deadline,
                expires_at=window.expires_at,
                forced=force,
                status="pending",
                claim_id=uuid4(),
                claimed_at=now,
                provider_attempts=previous.provider_attempts
                if isinstance(previous, MoodReminderOccurrence)
                else 0,
            )
            if previous and previous.card:
                # Re-publish the saved invitation without generating another entry or AI opening.
                card = previous.card.model_copy(
                    update={"published_at": now, "time_zone": schedule.zone.key}
                )
                claim = claim.model_copy(update={"entry_id": card.entry_id})
                ready = self._completed_occurrence(claim, "ready", None, now, card)
                if self.actions.save_mood_reminder(previous, ready, action=action, at=now):
                    return MoodReminderRun(status="ready", reminder_id=reminder_id)
                return MoodReminderRun(status="ineligible")
        if not self.actions.save_mood_reminder(previous, claim, action=action, at=now):
            return MoodReminderRun(status="ineligible")
        if isinstance(previous, MoodReminderOccurrence):
            self._release(previous)
        logger.info(
            "event=mood_reminder_claimed recording_id=%s reminder_id=%s attempts=%s",
            action.recording_id,
            claim.id,
            claim.provider_attempts,
        )
        return self._prepare_claim(action, claim)

    def _result(
        self, action: MoodAction, occurrence: StoredMoodReminder, reminder_id: UUID, now: datetime
    ) -> MoodReminderRun:
        if occurrence.card:
            if self._available(action, reminder_id, now):
                return MoodReminderRun(status="ready", reminder_id=reminder_id)
            return MoodReminderRun(status="skipped", reminder_id=reminder_id)
        if isinstance(occurrence, LegacyMoodReminderOccurrence):
            return MoodReminderRun(
                status="skipped", reminder_id=reminder_id, reason="legacy_unknown"
            )
        return MoodReminderRun(
            status=occurrence.status, reminder_id=reminder_id, reason=occurrence.reason
        )

    def _invalid_reason(
        self, action: MoodAction, occurrence: MoodReminderOccurrence, now: datetime
    ) -> MoodReminderReason | None:
        if (
            occurrence.action_revision != action.revision
            or not action.reminders_enabled
            or not self.actions.reminder_preferences().check_ins
            or action.state != "active"
            or action.settings.preferred_time_zone != occurrence.time_zone
        ):
            return "schedule_changed"
        if (
            now >= occurrence.generation_deadline
            or self.scheduled_day(action, now) != occurrence.local_date
        ):
            return "window_ended"
        if self.actions.mood_day_complete(action.id, occurrence.local_date):
            return "completed"
        if occurrence.entry_id is not None:
            try:
                entry = self.actions.load_entry(action.id, occurrence.entry_id)
            except ActionNotFoundError:
                return "entry_changed"
            if (
                entry.status != "draft"
                or not entry.adaptive
                or entry.values.relevant_date != occurrence.local_date
            ):
                return "entry_changed"
        return None

    def _sweep(self, action: MoodAction, now: datetime) -> None:
        day = now.astimezone(ZoneInfo(action.settings.preferred_time_zone or "UTC")).date()
        key = (action.revision, day)
        if self._swept.get(action.id) == key:
            return
        for occurrence in self.actions.pending_mood_reminders(action.id):
            if reason := self._invalid_reason(action, occurrence, now):
                self._cancel(occurrence, reason, now)
        self._swept[action.id] = key

    def _release(
        self, occurrence: MoodReminderOccurrence, previous: MoodPreparation | None = None
    ) -> None:
        if occurrence.entry_id and occurrence.preparation_generation_id:
            self.actions.release_preparation(
                occurrence.action_id,
                occurrence.entry_id,
                occurrence.preparation_generation_id,
                previous,
            )

    def _completed_occurrence(
        self,
        occurrence: MoodReminderOccurrence,
        status: MoodReminderStatus,
        reason: MoodReminderReason | None,
        now: datetime,
        card: MoodReminderCard | None = None,
    ) -> MoodReminderOccurrence:
        return occurrence.model_copy(
            update={
                "status": status,
                "reason": reason,
                "finished_at": now,
                "card": card,
                "claim_id": None,
                "claimed_at": None,
                "preparation_generation_id": None,
            }
        )

    def _cancel(
        self, occurrence: MoodReminderOccurrence, reason: MoodReminderReason, now: datetime
    ) -> bool:
        cancelled = self._completed_occurrence(occurrence, "cancelled", reason, now)
        if not self.actions.save_mood_reminder(occurrence, cancelled, action=None, at=now):
            return False
        logger.info("event=mood_reminder_cancelled reminder_id=%s reason=%s", occurrence.id, reason)
        return True

    def _changed(self, action: MoodAction, occurrence: MoodReminderOccurrence) -> MoodReminderRun:
        now = self.now()
        try:
            actual = self.actions.load_mood_action(action.id)
            current = self.actions.load_mood_reminder(action.id, occurrence.id)
            if isinstance(current, MoodReminderOccurrence):
                if current.status != "pending" or current.claim_id != occurrence.claim_id:
                    return self._result(actual, current, current.id, now)
                reason = self._invalid_reason(actual, current, now) or "entry_changed"
                if self._cancel(current, reason, now):
                    return MoodReminderRun(
                        status="cancelled", reminder_id=current.id, reason=reason
                    )
        except ActionNotFoundError:
            pass
        return MoodReminderRun(
            status="cancelled", reminder_id=occurrence.id, reason="entry_changed"
        )

    def _finish(
        self,
        action: MoodAction,
        occurrence: MoodReminderOccurrence,
        status: MoodReminderStatus,
        reason: MoodReminderReason | None = None,
        *,
        card: MoodReminderCard | None = None,
        preparation: MoodPreparation | None = None,
        previous_preparation: MoodPreparation | None = None,
    ) -> MoodReminderRun:
        now = self.now()
        if card:
            card = card.model_copy(update={"published_at": now})
        finished = self._completed_occurrence(occurrence, status, reason, now, card)
        if not self.actions.save_mood_reminder(
            occurrence,
            finished,
            action=action,
            at=now,
            preparation=preparation,
            previous_preparation=previous_preparation,
        ):
            return self._changed(action, occurrence)
        logger.info(
            "event=%s recording_id=%s reminder_id=%s status=%s reason=%s attempts=%s",
            "mood_reminder_published" if status == "ready" else "mood_reminder_finished",
            action.recording_id,
            occurrence.id,
            status,
            reason,
            occurrence.provider_attempts,
        )
        return MoodReminderRun(status=status, reminder_id=occurrence.id, reason=reason)

    def _prepare_claim(self, action: MoodAction, claim: MoodReminderOccurrence) -> MoodReminderRun:
        reserved = self.actions.reserve_mood_reminder_entry(action, claim, self.now())
        if reserved is None:
            return self._changed(action, claim)
        occurrence, entry = reserved
        prior = entry.ai_preparation
        claimed = False
        try:
            if not (prior and prior.status == "ready" and prior.opening):
                owned = occurrence.model_copy(
                    update={"preparation_generation_id": occurrence.claim_id}
                )
                if not self.actions.save_mood_reminder(
                    occurrence, owned, action=action, at=self.now()
                ):
                    return self._changed(action, occurrence)
                occurrence = owned
                entry, claimed = self.actions.claim_preparation(
                    action.id,
                    entry.id,
                    self.preparation.generator.model,
                    retry=True,
                    generation_id=occurrence.preparation_generation_id,
                    at=self.now(),
                )
                if not claimed:
                    current = entry.ai_preparation
                    if not (current and current.status == "ready" and current.opening):
                        waiting = occurrence.model_copy(
                            update={
                                "claim_id": None,
                                "claimed_at": None,
                                "preparation_generation_id": None,
                            }
                        )
                        if not self.actions.save_mood_reminder(
                            occurrence, waiting, action=action, at=self.now()
                        ):
                            return self._changed(action, occurrence)
                        return MoodReminderRun(status="pending", reminder_id=occurrence.id)
            return self._prepare(
                action, entry, occurrence, generate_opening=claimed, previous_preparation=prior
            )
        except (ActionNotFoundError, ActionConflictError):
            return self._changed(action, occurrence)
        finally:
            self._release(occurrence, prior)

    def _prepare(
        self,
        action: MoodAction,
        entry: MoodEntry,
        occurrence: MoodReminderOccurrence,
        *,
        generate_opening: bool,
        previous_preparation: MoodPreparation | None,
    ) -> MoodReminderRun:
        try:
            context, references = self.preparation.context(action, entry, at=self.now())
        except Exception as error:
            logger.warning(
                "event=mood_reminder_context_failed recording_id=%s error_type=%s",
                action.recording_id,
                type(error).__name__,
            )
            return self._finish(
                action,
                occurrence,
                "failed",
                "context_error",
                previous_preparation=previous_preparation,
            )
        context["opening_already_saved"] = not generate_opening
        known = {source.id for source in references}
        anchor = occurrence.local_date.isoformat()
        decision: MoodReminderDecision
        previous_attempts = occurrence.provider_attempts
        kept = None
        while occurrence.provider_attempts < MAX_REMINDER_ATTEMPTS:
            attempted = occurrence.model_copy(
                update={"provider_attempts": occurrence.provider_attempts + 1}
            )
            if not self.actions.save_mood_reminder(
                occurrence, attempted, action=action, at=self.now()
            ):
                return self._changed(action, occurrence)
            occurrence = attempted
            try:
                decision = self.preparation.generator.generate_reminder(
                    action.recording_id, self.prompt, context
                )
                if decision.decision == "skip":
                    return self._finish(
                        action,
                        occurrence,
                        "skipped",
                        "luna_skip",
                        previous_preparation=previous_preparation,
                    )
                if not decision.card_text or not decision.card_text.strip():
                    raise ValueError("Missing reminder text")
                text = self.preparation.normalize_date_text(decision.card_text.strip(), anchor)
                self.preparation.validate_dates(text, context["allowed_dates"])
                if not decision.source_ids or not set(decision.source_ids) <= known:
                    raise ValueError("Invalid reminder sources")
                opening = decision.opening
                if generate_opening:
                    if opening is None or not opening.source_ids:
                        raise ValueError("Missing reminder opening")
                    opening = self.preparation.normalize_dates(opening, anchor)
                    self.preparation.validate(
                        opening,
                        references,
                        context["allowed_dates"],
                        [],
                        context["required_brief_source_ids"],
                    )
                    self.preparation.validate_reason(
                        decision.reason,
                        opening,
                        context,
                        insist=occurrence.provider_attempts < MAX_REMINDER_ATTEMPTS,
                    )
                break
            except OverlookedReasonError:
                # Asked once more. A reminder is never lost because of it.
                kept = text, opening
                context["validation_feedback"] = LOOK_FOR_REASON
            except (ValueError, MoodPreparationProviderError) as error:
                reason = (
                    error.reason
                    if isinstance(error, MoodPreparationProviderError)
                    else "invalid_response"
                )
                logger.warning(
                    "event=mood_reminder_generation_failed recording_id=%s reminder_id=%s "
                    "attempt=%s reason=%s",
                    action.recording_id,
                    occurrence.id,
                    occurrence.provider_attempts,
                    reason,
                )
                if (
                    occurrence.provider_attempts >= MAX_REMINDER_ATTEMPTS
                    or reason == "not_configured"
                ):
                    if kept:
                        text, opening = kept
                        break
                    if self.preparation.validation_reason(error) == UNPROVEN and decision.reason:
                        # Still a reminder, in words that rest on nothing.
                        text, opening = NEUTRAL_CARD, self.preparation.neutral_opening()
                        break
                    return self._finish(
                        action,
                        occurrence,
                        "failed",
                        reason,
                        previous_preparation=previous_preparation,
                    )
                context["validation_feedback"] = REASON_FEEDBACK.get(
                    str(error), "Check the card, opening, source IDs and dates."
                )
        else:
            return self._finish(
                action,
                occurrence,
                "failed",
                "attempts_exhausted",
                previous_preparation=previous_preparation,
            )

        prepared = None
        if generate_opening:
            pending = entry.ai_preparation
            assert pending is not None and opening is not None
            prepared = pending.model_copy(
                update={
                    "status": "ready",
                    "opening": opening,
                    "sources": [source for source in references if source.id in opening.source_ids],
                    "generated_at": self.now(),
                    "provider_attempts": pending.provider_attempts
                    + occurrence.provider_attempts
                    - previous_attempts,
                }
            )
        card = MoodReminderCard(
            id=occurrence.id,
            action_id=action.id,
            entry_id=entry.id,
            local_date=occurrence.local_date,
            text=text,
            time_zone=occurrence.time_zone,
            published_at=self.now(),
        )
        return self._finish(action, occurrence, "ready", card=card, preparation=prepared)

    def _available(
        self, action: MoodAction, reminder_id: UUID, now: datetime
    ) -> MoodReminderCard | None:
        if action.schedule and not self.actions.action_is_confirmed(action):
            return None
        day = self.scheduled_day(action, now)
        if day is None or mood_reminder_id(action.id, day) != reminder_id:
            return None
        occurrence = self.actions.load_mood_reminder(action.id, reminder_id)
        if isinstance(occurrence, MoodReminderOccurrence) and (
            occurrence.status != "ready" or now >= occurrence.expires_at
        ):
            return None
        card = occurrence.card if occurrence else None
        if card is None or card.time_zone != action.settings.preferred_time_zone:
            return None
        schedule = reminder_schedule(action)
        assert schedule is not None and occurrence is not None
        window = schedule.window(day)
        if window is None or self._card_schedule_changed(occurrence, action, window):
            return None
        try:
            entry = self.actions.load_entry(action.id, card.entry_id)
        except ActionNotFoundError:
            return None
        if (
            entry.status != "draft"
            or entry.values.relevant_date != day
            or not entry.ai_preparation
            or entry.ai_preparation.status != "ready"
            or not entry.ai_preparation.opening
            or self.actions.mood_entry_day_complete(entry)
        ):
            return None
        return card

    def feed(self) -> MoodReminderFeed:
        cards = []
        if self.enabled and self.actions.reminder_preferences().check_ins:
            now = self.now()
            for action in self.actions.list_actions():
                if isinstance(action, MoodAction):
                    day = self.scheduled_day(action, now)
                    if day and (
                        card := self._available(action, mood_reminder_id(action.id, day), now)
                    ):
                        cards.append(card)
        return MoodReminderFeed(enabled=self.enabled, reminders=cards)

    def open(self, action_id: UUID, reminder_id: UUID) -> MoodEntry:
        try:
            action = self.actions.load_action(action_id)
            if self.enabled and isinstance(action, MoodAction):
                now = self.now()
                card = self._available(action, reminder_id, now)
                if card:
                    return self.actions.open_prepared_entry(
                        action,
                        card.entry_id,
                        now.astimezone(ZoneInfo(card.time_zone)),
                        expected_day=card.local_date,
                    )
        except (ActionNotFoundError, ActionConflictError):
            pass
        raise MoodReminderExpiredError("This reminder has expired or the check-in is complete.")
