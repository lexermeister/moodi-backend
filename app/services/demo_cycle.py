"""The demo controls for Maya's fictional week, in one guest workspace.

These controls only decide what time it is and stand in for the person's own taps. Reminders come
from the real scheduler, and every simulated record is saved by the service that saves real ones.
Nothing here approves an action, and nothing moves before the person has approved the plan.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from pathlib import Path
from threading import Lock
from time import monotonic, sleep
from uuid import NAMESPACE_URL, UUID, uuid5
from zoneinfo import ZoneInfo

from starlette.datastructures import State

from app.core.logging import get_logger
from app.schemas.action_schedule import ActionSchedule
from app.schemas.actions import (
    Action,
    ActivityAction,
    ConfirmMoodEntryRequest,
    MoodAction,
    PracticeAction,
    SaveTodoOutcomeRequest,
    TodoAction,
)
from app.schemas.demo_cycle import (
    AdvanceResponse,
    DemoCycleRecord,
    DemoCycleState,
    DemoStage,
    NextReminder,
)
from app.schemas.practice_attempts import SavePracticeAttemptRequest
from app.schemas.reminders import SessionAppointment
from app.services.action_schedule import action_alert_window, occurrence_schedule, one_off_alert
from app.services.actions import ActionService
from app.services.demo_clock import DemoClock
from app.services.demo_transcripts import NEXT_SESSION_DAYS, NEXT_SESSION_TIME
from app.services.demo_week import PRACTICE_DAYS, TODO_NOTE, mood_days
from app.services.mood_schedule import reminder_schedule
from app.services.recording_storage import DEMO_SESSION_SUFFIX
from app.services.reminder_scheduler import ReminderSchedule, scheduled_instant

logger = get_logger("services.demo_cycle")
# The week ends on the morning of the next session, with time to prepare for it.
WEEK_ENDS_AT = "09:00"
# When an agreed action has no time of day, the simulated Maya gets to it before lunch.
UNTIMED = "11:00"
# Another tick can already be writing this reminder, so give it time to finish.
DELIVERY_WAIT_SECONDS = 25


class DemoCycleBlocked(Exception):
    """The demo is not at a point where this control can be used."""


class DemoCycle:
    def __init__(self, services: State, clock: DemoClock) -> None:
        self.services = services
        self.clock = clock
        self.directory: Path = services.directory
        self.actions: ActionService = services.action_service
        self.path = self.directory / "demo" / "cycle.json"
        self.lock = Lock()

    def start(self, recording_id: UUID, time_zone: str, session_date: date) -> None:
        """Follow the sample that was just loaded. Records already made keep their label."""
        with self.lock:
            previous = self._load()
            self._save(
                DemoCycleRecord(
                    recording_id=recording_id,
                    time_zone=time_zone,
                    session_date=session_date,
                    simulated_ids=previous.simulated_ids if previous else [],
                )
            )

    def _load(self) -> DemoCycleRecord | None:
        if not self.path.is_file():
            return None
        return self.actions._load_model(
            self.path, DemoCycleRecord, "Failed to load the demo progress"
        )

    def _save(self, record: DemoCycleRecord) -> None:
        self.actions._atomic_write(self.path, record.model_dump(mode="json"))

    def state(self) -> DemoCycleState:
        record = self._load()
        stage = self._stage(record)
        following = stage in ("ready", "week_done")
        return DemoCycleState(
            stage=stage,
            offset_seconds=self.clock.offset.total_seconds(),
            recording_id=record.recording_id if record else None,
            reminders_available=self.services.mood_reminder_service.enabled,
            next_reminder=self._next_reminder(record) if following and record else None,
            simulated_ids=record.simulated_ids if record else [],
        )

    def _stage(self, record: DemoCycleRecord | None) -> DemoStage:
        if not self._only_samples():
            return "own_recording"
        storage = self.services.recording_storage
        if (
            record is None
            or storage.is_removed(record.recording_id)
            or not self._is_sample(record.recording_id)
        ):
            return "no_session"
        if not self._plan(record):
            return "review_plan"
        return "week_done" if record.week_done else "ready"

    def _is_sample(self, recording_id: UUID) -> bool:
        return (self.directory / f"{recording_id}{DEMO_SESSION_SUFFIX}").is_file()

    def _only_samples(self) -> bool:
        """A guest can also record a session of their own. The controls stay out of that one."""
        for path in self.directory.iterdir():
            try:
                recording_id = UUID(path.name[:36])
            except ValueError:
                continue
            if not self._is_sample(recording_id):
                return False
        return True

    def _plan(self, record: DemoCycleRecord) -> list[Action]:
        """Only what the person reviewed, switched on and confirmed."""
        return [
            action
            for action in self.actions.list_actions()
            if action.recording_id == record.recording_id
            and action.state == "active"
            and self.actions.action_is_confirmed(action)
        ]

    @contextmanager
    def own_recording(self) -> Iterator[None]:
        """Take in a guest's own session only on real time, and keep time still meanwhile.

        Once one is saved the controls stop for good, so a real recording never meets demo time.
        """
        with self.lock:
            if self.clock.offset:
                raise DemoCycleBlocked(
                    "This workspace is on demo time. Start over to record your own session."
                )
            yield

    @contextmanager
    def _approved(self) -> Iterator[DemoCycleRecord]:
        with self.lock:
            record = self._load()
            stage = self._stage(record)
            if record is None or stage not in ("ready", "week_done"):
                raise DemoCycleBlocked(
                    "Demo controls work only in a workspace with sample sessions."
                    if stage == "own_recording"
                    else "Review and confirm Maya's actions first."
                )
            yield record

    # Next reminder

    def _next_reminder(self, record: DemoCycleRecord) -> NextReminder | None:
        now = self.clock.now()
        upcoming = [item for action in self._plan(record) if (item := self._alert(action, now))]
        if session := self._session_alert(now):
            upcoming.append(session)
        return min(upcoming, key=lambda item: item.at, default=None)

    def _alert(self, action: Action, now: datetime) -> NextReminder | None:
        if isinstance(action, MoodAction):
            preview = self.services.mood_reminder_service.schedule_preview(action)
            if preview.next_reminder_at is None:
                return None
            return NextReminder(kind="check_in", action_id=action.id, at=preview.next_reminder_at)
        if (
            not self.services.recurring_reminder_service.enabled
            or not self.actions.reminder_preferences().actions
        ):
            return None
        schedule = action.schedule
        if schedule is None:
            return None
        if isinstance(action, TodoAction):
            if action.completed_at:
                return None
            kind, done = "todo", {entry.local_date for entry in action.occurrence_completions}
        elif isinstance(action, ActivityAction):
            attempts = self.services.activity_attempt_service.list_attempts(action.id)
            kind, done = "activity", self._logged_days(attempts)
        else:
            attempts = self.services.practice_attempt_service.list_attempts(action.id)
            kind, done = "practice", self._logged_days(attempts)
        at = self._next_alert(schedule, now, done)
        return NextReminder(kind=kind, action_id=action.id, at=at) if at else None

    @staticmethod
    def _logged_days(attempts) -> set[date | None]:
        return {attempt.relevant_date for attempt in attempts if attempt.status == "confirmed"}

    @staticmethod
    def _next_alert(schedule: ActionSchedule, now: datetime, done: set) -> datetime | None:
        if not schedule.repeat:
            window = one_off_alert(schedule)
            if window is None or window.scheduled_at <= now or schedule.date in done:
                return None
            return window.scheduled_at
        clock = schedule.time or schedule.date_only_time
        if schedule.alert in ("off", "legacy") or clock is None:
            return None
        occurrences = occurrence_schedule(schedule, clock)
        if occurrences is None:
            return None
        for day in occurrences.dates_from(now.astimezone(occurrences.zone).date()):
            window = action_alert_window(schedule, day)
            if window and window.scheduled_at > now and day not in done:
                return window.scheduled_at
        return None

    def _session_alert(self, now: datetime) -> NextReminder | None:
        service = self.services.session_reminder_service
        current = service.load()
        starts = service.starts_at(current)
        if not service.eligible(current) or current.published_at or starts is None:
            return None
        at = starts - timedelta(hours=current.lead_hours)
        return NextReminder(kind="session", action_id=None, at=at) if at > now else None

    def advance(self, expected: datetime) -> AdvanceResponse:
        """Move to the next approved reminder and let the reminder scheduler send it."""
        with self._approved() as record:
            upcoming = self._next_reminder(record)
            if upcoming is None:
                raise DemoCycleBlocked("No approved reminder is coming up.")
            if upcoming.at != expected:
                raise DemoCycleBlocked("The demo has already moved on.")
            self.clock.advance_to(upcoming.at + timedelta(seconds=1))
            delivered = self._deliver(upcoming)
            logger.info("event=demo_advanced kind=%s delivered=%s", upcoming.kind, delivered)
            return AdvanceResponse(state=self.state(), delivered=delivered)

    def _deliver(self, upcoming: NextReminder) -> bool:
        give_up = monotonic() + DELIVERY_WAIT_SECONDS
        while True:
            self.services.reminder_scheduler.tick()
            if self._has_card(upcoming):
                return True
            waiting = (
                upcoming.kind == "check_in"
                and upcoming.action_id is not None
                and self.actions.pending_mood_reminders(upcoming.action_id)
            )
            if not waiting or monotonic() >= give_up:
                return False
            sleep(0.5)

    def _has_card(self, upcoming: NextReminder) -> bool:
        if upcoming.kind == "session":
            return self.services.session_reminder_service.card() is not None
        if upcoming.kind == "check_in":
            cards = self.services.mood_reminder_service.feed().reminders
        elif upcoming.kind == "todo":
            cards = self.services.todo_reminder_service.feed()
        else:
            cards = [card for _, card in self.services.recurring_reminder_service.feed()]
        return any(card.action_id == upcoming.action_id for card in cards)

    # The week

    def simulate_week(self) -> DemoCycleState:
        """Fill in what is still open until the next session. Repeating it adds nothing."""
        with self._approved() as record:
            zone = ZoneInfo(record.time_zone)
            next_session = record.session_date + timedelta(days=NEXT_SESSION_DAYS)
            ends = scheduled_instant(next_session, WEEK_ENDS_AT, zone)
            assert ends is not None
            plan = self._plan(record)
            practices = {
                action.id: self._due_days(action.schedule, record, ends)
                for action in plan
                if isinstance(action, PracticeAction)
            }
            breathing = {day for due in practices.values() for day in due}
            todo_day = None
            for action in plan:
                if isinstance(action, TodoAction):
                    todo_day = self._finish_todo(record, action, ends) or todo_day
                elif isinstance(action, PracticeAction):
                    self._practise(record, action, practices[action.id])
            for action in plan:
                if isinstance(action, MoodAction):
                    self._check_in(record, action, ends, breathing, todo_day)
            self._agree_next_session(record, next_session)
            self.clock.advance_to(ends)
            record.week_done = True
            self._save(record)
            logger.info("event=demo_week_simulated records=%s", len(record.simulated_ids))
            return self.state()

    def _mark(self, record: DemoCycleRecord, record_id: UUID) -> None:
        """Label a record as simulated before it can be seen without the label."""
        if record_id not in record.simulated_ids:
            record.simulated_ids.append(record_id)
            self._save(record)

    @staticmethod
    def _due(
        occurrences: ReminderSchedule | None, record: DemoCycleRecord, ends: datetime
    ) -> dict[date, datetime]:
        """Every agreed day until the week ends. The day of the session is the presenter's own."""
        due = {}
        if occurrences is None:
            return due
        for day in occurrences.dates_from(record.session_date + timedelta(days=1)):
            at = scheduled_instant(day, occurrences.clock_time, occurrences.zone)
            if at is None:
                continue
            if at >= ends:
                break
            due[day] = at
        return due

    def _due_days(
        self, schedule: ActionSchedule | None, record: DemoCycleRecord, ends: datetime
    ) -> dict[date, datetime]:
        if schedule is None:
            return {}
        clock = schedule.time or schedule.date_only_time or UNTIMED
        return self._due(occurrence_schedule(schedule, clock), record, ends)

    def _check_in(
        self,
        record: DemoCycleRecord,
        action: MoodAction,
        ends: datetime,
        breathing: set[date],
        todo_day: date | None,
    ) -> None:
        due = self._due(reminder_schedule(action), record, ends)
        scale = action.settings.configuration.scale
        if scale is None:
            return
        saved = self.actions.list_entries(action.id)
        entries = {entry.values.relevant_date: entry for entry in saved}
        for day, planned in mood_days(due, breathing, todo_day).items():
            existing = entries.get(day)
            # A check-in the person saved or started is theirs, even if it isn't finished.
            if existing and (
                existing.status == "confirmed"
                or not (existing.prepared_only or existing.id in record.simulated_ids)
            ):
                continue
            with self.clock.at(due[day] + timedelta(minutes=6)):
                entry = self.actions.open_daily(action.id, record.time_zone, adaptive=True)
                self._mark(record, entry.id)
                self.actions.confirm_entry(
                    action.id,
                    entry.id,
                    ConfirmMoodEntryRequest(
                        values=entry.values.model_copy(
                            update={
                                "mood_value": planned.score,
                                "scale_id": scale.id,
                                "context": planned.note,
                                "current_step": "review",
                            }
                        ),
                        expected_revision=entry.revision,
                        idempotency_key=f"demo-week:{entry.id}",
                    ),
                )

    def _practise(
        self, record: DemoCycleRecord, action: PracticeAction, due: dict[date, datetime]
    ) -> None:
        service = self.services.practice_attempt_service
        started = {attempt.relevant_date for attempt in service.list_attempts(action.id)}
        minutes = action.settings.duration_minutes or 5
        for index, (day, at) in enumerate(due.items()):
            if day in started:
                continue
            planned = PRACTICE_DAYS[index % len(PRACTICE_DAYS)]
            actual = round(minutes * planned.share, 1)
            attempt_id = uuid5(NAMESPACE_URL, f"moodi:demo-week:{action.id}:{day}")
            self._mark(record, attempt_id)
            with self.clock.at(at + timedelta(minutes=minutes + 2)):
                service.save_attempt(
                    action.id,
                    attempt_id,
                    SavePracticeAttemptRequest(
                        status="confirmed",
                        relevant_date=day,
                        outcome=planned.outcome,
                        actual_minutes=actual,
                        tension_before=planned.before,
                        tension_after=planned.after,
                        before_rating_retrospective=False,
                        notes=planned.note,
                        timer_elapsed_seconds=round(actual * 60),
                        timer_used=True,
                        current_step="review",
                        action_revision=action.revision,
                        expected_revision=0,
                    ),
                    # The note is already short, and the simulation makes no AI request.
                    summarize=False,
                )

    def _finish_todo(
        self, record: DemoCycleRecord, action: TodoAction, ends: datetime
    ) -> date | None:
        """Finish the one-off to-do on its own day. Returns the day it was simulated on."""
        simulated = next(
            (item for item in action.outcomes if item.id in record.simulated_ids), None
        )
        if simulated:
            return simulated.relevant_date
        if action.completed_at or action.outcomes or (action.schedule and action.schedule.repeat):
            return None
        for day, at in self._due_days(action.schedule, record, ends).items():
            at += timedelta(minutes=12)
            with self.clock.at(at):
                saved, _ = self.actions.save_todo_outcome(
                    action.id,
                    SaveTodoOutcomeRequest(
                        outcome="completed",
                        relevant_date=day,
                        note=TODO_NOTE,
                        expected_revision=action.revision,
                        time_zone=record.time_zone,
                    ),
                    at,
                )
            self._mark(record, saved.outcomes[-1].id)
            return day
        return None

    def _agree_next_session(self, record: DemoCycleRecord, day: date) -> None:
        """Keep the date the person set. Otherwise use the one agreed in the session."""
        service = self.services.session_reminder_service
        if service.load().appointment is None:
            service.save_appointment(
                SessionAppointment(date=day, time=NEXT_SESSION_TIME, time_zone=record.time_zone)
            )
