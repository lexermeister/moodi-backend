import asyncio
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from app.core.logging import get_logger

logger = get_logger("services.reminder_scheduler")
POLL_SECONDS = 15
DELIVERY_WINDOW = timedelta(minutes=15)


class ReminderSource(Protocol):
    def target_ids(self) -> Iterable[UUID]: ...

    def run(self, target_id: UUID, /) -> object: ...


class ReminderScheduler:
    def __init__(
        self, *sources: ReminderSource, after_tick: Callable[[], None] | None = None
    ) -> None:
        self.sources = sources
        self.after_tick = after_tick

    def tick(self) -> None:
        for source in self.sources:
            try:
                for target_id in source.target_ids():
                    try:
                        source.run(target_id)
                    except Exception as error:
                        logger.warning(
                            "event=reminder_run_failed error_type=%s", type(error).__name__
                        )
            except Exception as error:
                logger.warning("event=reminder_source_failed error_type=%s", type(error).__name__)

        if self.after_tick:
            try:
                self.after_tick()
            except Exception as error:
                logger.warning(
                    "event=reminder_push_tick_failed error_type=%s", type(error).__name__
                )

    async def watch(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            await asyncio.to_thread(self.tick)
            try:
                await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
            except TimeoutError:
                continue


async def run_owner_reminders[T](
    owners: Iterable[T], run: Callable[[T], None], stop: asyncio.Event
) -> None:
    """Allow independent owners to progress while bounding provider concurrency."""
    slots = asyncio.Semaphore(4)

    async def tick(owner: T) -> None:
        async with slots:
            if stop.is_set():
                return
            try:
                await asyncio.to_thread(run, owner)
            except Exception as error:
                logger.warning("event=reminder_owner_failed error_type=%s", type(error).__name__)

    await asyncio.gather(*(tick(owner) for owner in owners))


@dataclass(frozen=True)
class ReminderWindow:
    scheduled_at: datetime
    expires_at: datetime

    def deadline(self, grace: timedelta, *, forced_at: datetime | None = None) -> datetime:
        return min((forced_at or self.scheduled_at) + grace, self.expires_at)


def cadence_weekdays(cadence: str, weekday: int | None) -> frozenset[int] | None:
    if cadence == "weekly" and weekday is not None:
        return frozenset({weekday})
    return frozenset(range(5)) if cadence == "weekdays" else None


@dataclass(frozen=True)
class ReminderSchedule:
    weekdays: frozenset[int] | None
    every_days: int | None
    clock_time: str
    zone: ZoneInfo
    start: date | None
    end: date | None

    def includes(self, day: date) -> bool:
        return not (
            (self.start and day < self.start)
            or (self.end and day > self.end)
            or (self.weekdays is not None and day.weekday() not in self.weekdays)
            or (self.every_days and self.start and (day - self.start).days % self.every_days)
        )

    def dates_from(self, day: date) -> Iterator[date]:
        day = max(day, self.start) if self.start else day
        while self.end is None or day <= self.end:
            if self.includes(day):
                yield day
            if day == date.max:
                break
            day += timedelta(days=1)

    def window(self, day: date) -> ReminderWindow | None:
        return one_off_window(day, self.clock_time, self.zone)


def one_off_window(day: date, clock_time: str, zone: ZoneInfo) -> ReminderWindow | None:
    instant = scheduled_instant(day, clock_time, zone)
    return ReminderWindow(instant, local_day_expiry(day, zone)) if instant is not None else None


def scheduled_instant(day: date, clock_time: str, zone: ZoneInfo) -> datetime | None:
    # First occurrence at the autumn overlap. At the spring gap, advance to the
    # first valid wall-clock minute in the same local day.
    local = datetime.combine(day, time.fromisoformat(clock_time))
    while local.date() == day:
        candidate = local.replace(tzinfo=zone, fold=0).astimezone(UTC)
        if candidate.astimezone(zone).replace(tzinfo=None) == local:
            return candidate
        if local.date() == date.max and local.time() >= time(23, 59):
            break
        local += timedelta(minutes=1)
    return None


def local_day_expiry(day: date, zone: ZoneInfo) -> datetime:
    # Some timezone transitions skip midnight or even the following calendar day.
    while day < date.max:
        day += timedelta(days=1)
        instant = scheduled_instant(day, "00:00", zone)
        if instant is not None:
            return instant
    return datetime.max.replace(tzinfo=UTC)
