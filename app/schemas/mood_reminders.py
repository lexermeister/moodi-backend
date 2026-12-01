from datetime import date, datetime
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

from pydantic import Field

from app.schemas.mood_preparation import MoodOpening
from app.schemas.session_insights import StrictModel


def mood_reminder_id(action_id: UUID, day: date) -> UUID:
    return uuid5(NAMESPACE_URL, f"moodi:reminder:{action_id}:{day}")


class MoodReminderDecision(StrictModel):
    decision: Literal["send", "skip"]
    card_text: str | None = Field(max_length=160)
    source_ids: list[str] = Field(max_length=3)
    opening: MoodOpening | None


class MoodReminderCard(StrictModel):
    id: UUID
    action_id: UUID
    entry_id: UUID
    local_date: date
    text: str
    time_zone: str
    published_at: datetime


class MoodReminderOccurrence(StrictModel):
    card: MoodReminderCard | None = None


class MoodReminderFeed(StrictModel):
    enabled: bool
    reminders: list[MoodReminderCard]


class MoodReminderPreference(StrictModel):
    enabled: bool


class MoodReminderRun(StrictModel):
    status: Literal["ineligible", "pending", "ready", "skipped"]
    reminder_id: UUID | None = None
