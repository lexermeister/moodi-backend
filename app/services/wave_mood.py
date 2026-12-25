"""Collect a mood check-in in chat before creating or updating its saved entry."""

import re

from app.schemas.actions import ConfirmMoodEntryRequest, MoodAction, MoodEntry, MoodEntryValues
from app.schemas.agent import Outcome
from app.schemas.wave import PendingWaveMood, WaveDecision, WaveReply
from app.services.actions import ActionConflictError, ActionService
from app.services.wave_ui import mood_consent_offer, mood_details_offer

THANKS = "Thanks for telling me. Is there anything else you’d like to share?"
DECLINE = re.compile(r"^(?:no(?: thanks)?|not now|nope)[.!]?$", re.I)
ASSENT = re.compile(r"^(?:yes(?: please)?|yeah|sure|go ahead|please do)[.!]?$", re.I)
DIRECT_REQUEST = re.compile(
    r"^(?:(?:please|can you|could you)\s+)?(?:log|record|save)\s+(?:my|today.s)\s+mood\b",
    re.I,
)
SKIP_MOOD_DETAILS = re.compile(
    r"^(?:skip(?: it)?|nothing else|no(?: thanks)?|i.d rather not|just (?:log|save) it)[.!]?$",
    re.I,
)
RATING_WORDS = (
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
    "ten",
)
type MoodCollection = tuple[PendingWaveMood | None, WaveReply | None, Outcome]


def rating_was_stated(message: str, value: int) -> bool:
    # The model can parse a written number, but it cannot turn "great" into a rating.
    if re.search(r"(?:/|out of)\s*(?!10\b|ten\b)\w+", message, re.I):
        return False
    message = re.split(r"\s*(?:/|out of)\s*(?:10|ten)\b", message, maxsplit=1, flags=re.I)[0]
    return (
        re.search(rf"(?<![\w.])(?:{value}|{RATING_WORDS[value]})(?!\w|\.\d)", message, re.I)
        is not None
    )


def collect_mood(
    action: MoodAction,
    pending: PendingWaveMood,
    decision: WaveDecision,
    message: str,
    *,
    first: bool,
) -> MoodCollection:
    if not first and decision.mood_consent == "no":
        return (
            None,
            WaveReply(message=f"Of course. I’ll leave it unlogged. {THANKS}"),
            "wave_left_unlogged",
        )
    consent = pending.consented or (
        bool(DIRECT_REQUEST.match(message))
        if first
        else decision.mood_consent == "yes" or bool(ASSENT.fullmatch(message))
    )
    if not consent and not first and DECLINE.fullmatch(message):
        return (
            None,
            WaveReply(message=f"Of course. I’ll leave it unlogged. {THANKS}"),
            "wave_left_unlogged",
        )

    config = action.settings.configuration
    rating = decision.mood_value
    if rating is not None and not rating_was_stated(message, rating):
        rating = None
    pending = pending.model_copy(
        update={
            "consented": consent,
            "value": rating if rating is not None else pending.value,
            "feeling": decision.mood_feeling or pending.feeling,
            "label": decision.mood_label or pending.label,
            "context": decision.mood_context or pending.context,
        }
    )
    if not consent:
        return (
            pending,
            WaveReply(
                message="Thanks for telling me. Would you like to record that as a mood check-in?",
                waiting=True,
                can_skip=True,
                offer=mood_consent_offer(),
            ),
            "wave_mood_consent_pending",
        )
    if config.scale and pending.value is None:
        return (
            pending,
            WaveReply(
                message=(
                    f"Thinking about the whole day, how would you rate your mood from 0 "
                    f"({config.scale.minimum_label}) to 10 ({config.scale.maximum_label})?"
                ),
                waiting=True,
                can_skip=True,
            ),
            "wave_mood_rating_pending",
        )
    if not config.scale and not pending.label:
        if pending.feeling and len(pending.feeling) <= 120:
            pending.label = pending.feeling
        else:
            return (
                pending,
                WaveReply(
                    message="What word or short phrase best describes how you felt today?",
                    waiting=True,
                    can_skip=True,
                ),
                "wave_mood_rating_pending",
            )
    if pending.context or (
        pending.asked_details
        and (decision.mood_feeling or decision.skip_details or SKIP_MOOD_DETAILS.fullmatch(message))
    ):
        return pending, None, "wave_saved"
    pending.asked_details = True
    question = (
        "Anything about your day you’d like to add? You can skip this."
        if pending.feeling or pending.label
        else "What feeling stood out today, and what was going on? You can skip this."
    )
    return (
        pending,
        WaveReply(message=question, waiting=True, can_skip=True, offer=mood_details_offer()),
        "wave_mood_details_pending",
    )


def save_mood(
    actions: ActionService,
    action: MoodAction,
    pending: PendingWaveMood,
    time_zone: str,
    key: str,
) -> tuple[MoodEntry | None, str | None]:
    if not pending.consented:
        raise ValueError("Wave mood recording requires consent")
    config = action.settings.configuration
    if (config.scale and pending.value is None) or (not config.scale and not pending.label):
        raise ValueError("Wave mood recording requires a rating or label")
    entry = actions.open_daily(action.id, time_zone)
    if entry.values.relevant_date != pending.day:
        return None, "It’s a new day, so I’ve left that check-in unsaved."
    if entry.status == "confirmed":
        return None, "You’ve already logged today’s mood."
    if (
        entry.values.mood_value is not None
        or entry.values.mood_label is not None
        or entry.values.summary_input()
        or entry.values.current_step != "mood"
    ):
        return None, "There’s already a mood check-in in progress. I’ve left it as it is."
    values = MoodEntryValues.model_validate(
        entry.values.model_dump()
        | {
            "mood_value": pending.value if config.scale else None,
            "scale_id": config.scale.id if config.scale else None,
            "mood_label": pending.label if not config.scale else None,
            "custom_feeling": pending.feeling,
            "context": pending.context,
            "current_step": "review",
        }
    )
    try:
        saved = actions.confirm_entry(
            action.id,
            entry.id,
            ConfirmMoodEntryRequest(
                values=values, expected_revision=entry.revision, idempotency_key=key
            ),
        )
    except ActionConflictError:
        return None, "Your mood check-in changed while we were chatting. I left it as it is."
    return saved, None
