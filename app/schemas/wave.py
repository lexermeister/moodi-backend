from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator

from app.schemas.session_insights import StrictModel

type WaveOperation = Literal[
    "read_wave_actions",
    "read_wave_reminders",
    "show_wave_actions",
    "complete_wave_action",
    "log_wave_mood",
    "open_wave_action",
    "update_wave_reminder",
    "open_wave_reminders",
    "open_wave_recording",
    "open_wave_review",
    "open_wave_brief",
    "clarify_wave",
]


class WaveTurn(StrictModel):
    message: str = Field(min_length=1, max_length=1500, pattern=r"\S")
    previous: str | None = Field(default=None, max_length=3000)
    time_zone: str = Field(min_length=1, max_length=120)

    @field_validator("time_zone")
    @classmethod
    def valid_zone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Choose a valid timezone") from error
        return value


class WaveDecision(StrictModel):
    choice: WaveOperation
    matches: list[int] = Field(max_length=8)
    outcome: Literal["completed", "partly_completed", "skipped", "stopped_early"] | None
    mood_value: int | None = Field(ge=0, le=10, strict=True)
    mood_label: str | None = Field(max_length=120)
    activity: str | None = Field(max_length=200)
    day_offset: Literal[-1, 0, 1] | None
    time: str | None = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    question: str | None = Field(max_length=160)


class WaveReply(StrictModel):
    message: str
    waiting: bool = False
    changed: bool = False
    destination: (
        Literal["recording", "review", "brief", "reminders", "mood", "activity", "practice", "todo"]
        | None
    ) = None
    action_id: UUID | None = None
