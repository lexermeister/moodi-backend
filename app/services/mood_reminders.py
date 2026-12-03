import asyncio
from collections.abc import Callable
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger
from app.schemas.actions import MoodAction, MoodEntry
from app.schemas.mood_reminders import (
    MoodReminderCard,
    MoodReminderDecision,
    MoodReminderFeed,
    MoodReminderOccurrence,
    MoodReminderRun,
    mood_reminder_id,
)
from app.services.actions import ActionConflictError, ActionNotFoundError, ActionService
from app.services.mood_preparation import MoodPreparationService
from app.services.transcription import MoodPreparationProviderError

logger = get_logger("services.mood_reminders")
DELIVERY_WINDOW = timedelta(minutes=15)


class MoodReminderExpiredError(Exception):
    """The check-in associated with the reminder can no longer be opened."""


def scheduled_instant(day: date, clock_time: str, zone: ZoneInfo) -> datetime | None:
    # Use the first occurrence at the fall change. At the spring change, start at
    # the first valid wall-clock minute after the chosen time in the same day.
    local = datetime.combine(day, time.fromisoformat(clock_time))
    while local.date() == day:
        candidate = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if candidate.astimezone(zone).replace(tzinfo=None) == local:
            return candidate
        local += timedelta(minutes=1)
    return None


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
            Path(__file__).resolve().parents[1] / "prompts" / "mood_reminder_v1.txt"
        ).read_text(encoding="utf-8")
        self.run_lock = Lock()

    @staticmethod
    def scheduled_day(action: MoodAction, now: datetime) -> date | None:
        settings = action.settings
        if (
            action.state != "active"
            or not action.reminders_enabled
            or settings.configuration.input_kind != "numeric_0_10"
            or not settings.cadence
            or not settings.preferred_check_in_time
            or not settings.preferred_time_zone
        ):
            return None
        day = now.astimezone(ZoneInfo(settings.preferred_time_zone)).date()
        if (
            (settings.start_date and day < settings.start_date)
            or (settings.end_date and day > settings.end_date)
            or (settings.cadence == "weekdays" and day.weekday() >= 5)
            or (settings.cadence == "weekly" and day.weekday() != settings.weekly_weekday)
        ):
            return None
        return day

    def _due(self, action: MoodAction, day: date, now: datetime) -> bool:
        settings = action.settings
        assert settings.preferred_check_in_time and settings.preferred_time_zone
        threshold = scheduled_instant(
            day, settings.preferred_check_in_time, ZoneInfo(settings.preferred_time_zone)
        )
        return threshold is not None and threshold <= now < threshold + DELIVERY_WINDOW

    async def watch(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await asyncio.to_thread(self.tick)
            try:
                await asyncio.wait_for(stop.wait(), timeout=15)
            except TimeoutError:
                continue

    def tick(self) -> None:
        try:
            for action in self.actions.list_actions():
                if isinstance(action, MoodAction) and action.reminders_enabled:
                    try:
                        self.run(action.id)
                    except (ActionNotFoundError, ActionConflictError):
                        continue
        except Exception as error:
            logger.warning("event=mood_reminder_tick_failed error_type=%s", type(error).__name__)

    def run(self, action_id: UUID, *, force: bool = False) -> MoodReminderRun:
        if not self.enabled:
            return MoodReminderRun(status="ineligible")
        if not self.run_lock.acquire(blocking=False):
            return MoodReminderRun(status="pending")
        try:
            return self._run(action_id, force=force)
        finally:
            self.run_lock.release()

    def _run(self, action_id: UUID, *, force: bool) -> MoodReminderRun:
        action = self.actions.load_action(action_id)
        now = self.now()
        day = self.scheduled_day(action, now) if isinstance(action, MoodAction) else None
        if day is None:
            return MoodReminderRun(status="ineligible")
        assert isinstance(action, MoodAction)
        reminder_id = mood_reminder_id(action.id, day)
        previous_occurrence = self.actions.load_mood_reminder(action.id, reminder_id)
        if previous_occurrence is not None:
            card = self._available(action, reminder_id, now)
            return (
                MoodReminderRun(status="ready", reminder_id=card.id)
                if card
                else MoodReminderRun(status="skipped")
            )
        if not force and not self._due(action, day, now):
            return MoodReminderRun(status="ineligible")
        zone = action.settings.preferred_time_zone
        assert zone is not None
        entry = self.actions.open_daily(action.id, zone, adaptive=True, at=now, prepare_only=True)
        if entry.status != "draft" or not entry.adaptive or entry.values.relevant_date != day:
            return MoodReminderRun(status="ineligible")

        prior = entry.ai_preparation
        needs_opening = not (prior and prior.status == "ready" and prior.opening)
        claimed = False
        if needs_opening:
            entry, claimed = self.actions.claim_preparation(
                action.id, entry.id, self.preparation.generator.model, retry=True
            )
            current = entry.ai_preparation
            if entry.status != "draft":
                return MoodReminderRun(status="ineligible")
            if not claimed and not (current and current.status == "ready" and current.opening):
                return MoodReminderRun(status="pending")

        try:
            card = self._prepare(action, entry, reminder_id, day, generate_opening=claimed)
        finally:
            if claimed and entry.ai_preparation:
                self.actions.release_preparation(
                    action.id, entry.id, entry.ai_preparation.generation_id, prior
                )
        publish_time = self.now()
        if self.scheduled_day(action, publish_time) != day or (
            not force and not self._due(action, day, publish_time)
        ):
            return MoodReminderRun(status="skipped")
        if card:
            card = card.model_copy(update={"published_at": publish_time})
        saved = self.actions.save_mood_reminder(
            action, entry.id, reminder_id, MoodReminderOccurrence(card=card)
        )
        if saved and card:
            logger.info("event=mood_reminder_published recording_id=%s", action.recording_id)
            return MoodReminderRun(status="ready", reminder_id=card.id)
        return MoodReminderRun(status="skipped")

    def _prepare(
        self,
        action: MoodAction,
        entry: MoodEntry,
        reminder_id: UUID,
        day: date,
        *,
        generate_opening: bool,
    ) -> MoodReminderCard | None:
        try:
            context, references = self.preparation.context(action, entry, at=self.now())
        except Exception as error:
            logger.warning(
                "event=mood_reminder_context_failed recording_id=%s error_type=%s",
                action.recording_id,
                type(error).__name__,
            )
            return None
        context["opening_already_saved"] = not generate_opening
        known = {source.id for source in references}
        anchor = day.isoformat()
        decision: MoodReminderDecision
        for attempt in range(1, 3):
            try:
                decision = self.preparation.generator.generate_reminder(
                    action.recording_id, self.prompt, context
                )
                if decision.decision == "skip":
                    return None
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
                break
            except (ValueError, MoodPreparationProviderError) as error:
                reason = error.reason if isinstance(error, MoodPreparationProviderError) else None
                logger.warning(
                    "event=mood_reminder_generation_failed recording_id=%s attempt=%s reason=%s",
                    action.recording_id,
                    attempt,
                    reason or "invalid_response",
                )
                if attempt == 2 or reason == "not_configured":
                    return None
                context["validation_feedback"] = "Check the card, opening, source IDs and dates."

        if generate_opening:
            pending = entry.ai_preparation
            assert pending is not None and opening is not None
            saved = self.actions.finish_preparation(
                action.id,
                entry.id,
                pending.model_copy(
                    update={
                        "status": "ready",
                        "opening": opening,
                        "sources": [
                            source for source in references if source.id in opening.source_ids
                        ],
                        "generated_at": self.now(),
                        "provider_attempts": pending.provider_attempts + attempt,
                    }
                ),
            )
            if (
                not saved.ai_preparation
                or saved.ai_preparation.status != "ready"
                or saved.ai_preparation.generation_id != pending.generation_id
            ):
                return None
        assert action.settings.preferred_time_zone
        return MoodReminderCard(
            id=reminder_id,
            action_id=action.id,
            entry_id=entry.id,
            local_date=day,
            text=text,
            time_zone=action.settings.preferred_time_zone,
            published_at=self.now(),
        )

    def _available(
        self, action: MoodAction, reminder_id: UUID, now: datetime
    ) -> MoodReminderCard | None:
        day = self.scheduled_day(action, now)
        if day is None or mood_reminder_id(action.id, day) != reminder_id:
            return None
        occurrence = self.actions.load_mood_reminder(action.id, reminder_id)
        card = occurrence.card if occurrence else None
        if card is None or card.time_zone != action.settings.preferred_time_zone:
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
        if self.enabled:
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
                        action, card.entry_id, now.astimezone(ZoneInfo(card.time_zone))
                    )
        except (ActionNotFoundError, ActionConflictError):
            pass
        raise MoodReminderExpiredError("This reminder has expired or the check-in is complete.")
