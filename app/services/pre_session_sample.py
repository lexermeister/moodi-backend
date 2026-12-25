"""Server-owned fictional records for exercising the read-only report workflow."""

from datetime import date, timedelta
from hashlib import sha256
from uuid import UUID

from app.schemas.pre_session_facts import ActionOutcome, IntervalFacts, RecordedOutcome
from app.schemas.pre_session_insights import BriefSection, BriefSectionKey, PreSessionBrief
from app.services.pre_session_facts import metric_series

SAMPLE_NOTE = "I’d like to start by talking about what made it easier to leave the apartment."
SAMPLE_DISCUSSION = "Could we talk about how to make the first step feel easier on busy days?"
RECAP = [
    "You talked about feeling stuck after work and wanting to get outside more.",
    "You noticed that putting on your shoes made it easier to head downstairs.",
    "You planned to try a short walk, check in with your mood, and practise slow breathing.",
]
SAMPLE_TEXT: dict[BriefSectionKey, str] = {
    "last_session": "\n".join(RECAP),
    "since_last_session": (
        "Work ran late on a day you planned to walk. "
        "On another day, you made it as far as the lobby."
    ),
    "mood": (
        "Your whole-day mood varied across the days you checked in. "
        "You described feeling less tense after one breathing practice."
    ),
    "carry_forward": (
        "What made the shorter walk feel doable, and what got in the way on busy days?"
    ),
}


def build_sample(recording_id: UUID, end: date) -> PreSessionBrief:
    start = end - timedelta(days=6)

    def day(offset: int) -> date:
        return start + timedelta(days=offset)

    series = metric_series(
        [
            (day(0), {"mood_value": 3, "scale_id": "sample", "energy_value": 2}),
            (day(1), {"mood_value": 0, "scale_id": "sample", "sleep_quality_value": 4}),
            (day(3), {"mood_value": 5, "scale_id": "sample", "energy_value": 4}),
            (
                day(5),
                {
                    "mood_value": 6,
                    "scale_id": "sample",
                    "sleep_quality_value": 6,
                    "motivation_value": 5,
                },
            ),
            (day(6), {"mood_value": 4, "scale_id": "sample", "energy_value": 3}),
        ]
    )
    actions = [
        ActionOutcome(
            kind="record_mood",
            title="Record mood",
            schedule="recorded",
            records=[
                RecordedOutcome(day=rating.day, outcome="completed") for rating in series[0].ratings
            ],
        ),
        ActionOutcome(
            kind="do_enjoyable_or_meaningful_activity",
            title="Try a short walk",
            schedule="recorded",
            records=[
                RecordedOutcome(day=day(1), outcome="skipped"),
                RecordedOutcome(day=day(3), outcome="partly_completed"),
                RecordedOutcome(day=day(5), outcome="completed"),
            ],
        ),
        ActionOutcome(
            kind="practise_relaxation_breathing",
            title="Practise slow breathing",
            schedule="unknown",
            records=[RecordedOutcome(day=day(4), outcome="completed")],
            in_progress=True,
        ),
        ActionOutcome(
            kind="todo",
            title="Note one work request",
            schedule="unknown",
            records=[RecordedOutcome(day=day(6), outcome="completed")],
        ),
    ]
    return PreSessionBrief(
        session_date=start - timedelta(days=1),
        period_start=start,
        period_end=end,
        has_interval_records=True,
        facts=IntervalFacts(time_zone="UTC", eligible_days=7, actions=actions, metrics=series),
        sections=[
            BriefSection(key=key, text=value, bullets=RECAP if key == "last_session" else [])
            for key, value in SAMPLE_TEXT.items()
        ],
        brief_id=sha256(f"pre-session-sample:{recording_id}".encode()).hexdigest(),
        revision=1,
    )


def shared_points_are_fictional(key: BriefSectionKey, points: list[str]) -> bool:
    allowed = set(RECAP if key == "last_session" else [SAMPLE_TEXT[key]])
    if key == "carry_forward":
        allowed.add(SAMPLE_DISCUSSION)
    return set(points) <= allowed and len(set(points)) == len(points)
