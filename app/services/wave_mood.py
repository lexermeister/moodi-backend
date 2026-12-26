"""Collect a mood check-in in chat before creating or updating its saved entry."""

import re

from app.schemas.actions import ConfirmMoodEntryRequest, MoodAction, MoodEntry, MoodEntryValues
from app.schemas.agent import Outcome
from app.schemas.session_insights import MoodMeasurement
from app.schemas.wave import PendingWaveMood, WaveDecision, WaveReply
from app.services.actions import ActionConflictError, ActionService
from app.services.wave_draft import LOOKS_RIGHT, add_words, draft_reply, own_words, want_to_add
from app.services.wave_ratings import read_ratings
from app.services.wave_response import LEFT_UNLOGGED, listed
from app.services.wave_ui import mood_consent_offer

DECLINE = re.compile(r"^(?:no(?: thanks)?|not now|nope)[.!]?$", re.I)
ASSENT = re.compile(r"^(?:yes(?: please)?|yeah|sure|go ahead|please do)[.!]?$", re.I)
DIRECT_REQUEST = re.compile(
    r"^(?:(?:please|can you|could you)\s+)?(?:log|record|save)\s+(?:my|today.s)\s+mood\b",
    re.I,
)
# Each measure a plan can ask for, the pending field that holds it and what the person sees.
FIELDS: dict[MoodMeasurement, tuple[str, str]] = {
    "mood": ("value", "Mood"),
    "energy": ("energy_value", "Energy"),
    "sleep_quality": ("sleep_quality_value", "Sleep quality"),
    "motivation": ("motivation_value", "Motivation"),
}
type MoodCollection = tuple[PendingWaveMood | None, WaveReply | None, Outcome]


def agreed_measures(action: MoodAction) -> list[MoodMeasurement]:
    """What this plan scores from 0 to 10. A plan that uses words for mood has no mood score."""
    return [
        measure
        for measure in FIELDS
        if measure in action.settings.what_to_record
        and (measure != "mood" or action.settings.configuration.scale)
    ]


def names(measures: list[MoodMeasurement]) -> str:
    return listed([FIELDS[measure][1].lower() for measure in measures])


def collect_mood(
    action: MoodAction,
    pending: PendingWaveMood,
    decision: WaveDecision,
    message: str,
    *,
    first: bool,
    confirmed: bool = False,
    editing: bool = False,
) -> MoodCollection:
    config = action.settings.configuration
    if confirmed and (pending.value is not None if config.scale else pending.label):
        return pending, None, "wave_mood_ready"
    if not first and (
        decision.mood_consent == "no" or (not pending.consented and DECLINE.fullmatch(message))
    ):
        return None, WaveReply(message=LEFT_UNLOGGED), "wave_left_unlogged"

    agreed = agreed_measures(action)
    ratings = read_ratings(
        message,
        {
            "mood": decision.mood_value,
            "energy": decision.energy_value,
            "sleep_quality": decision.sleep_quality_value,
            "motivation": decision.motivation_value,
        },
        asking=pending.asking,
    )
    scores = {key: value for key, value in ratings.values.items() if key in agreed}
    conflicts = {key: value for key, value in ratings.conflicts.items() if key in agreed}
    # Only their own words go in. A reworded circumstance falls back to what they wrote.
    added = own_words(decision.mood_context, [message])
    if decision.mood_context and not added and not pending.context:
        added = message
    context = add_words(pending.context, added, 1500, replace=editing)
    # A score the plan never asked for stays in their words. It does not become a measurement.
    extra = [
        f"{FIELDS[key][1]} {value}/10"
        for key, value in ratings.values.items()
        if key not in agreed and f"{FIELDS[key][1]} {value}/10" not in (context or "")
    ]
    pending = pending.model_copy(
        update={
            # Giving a score they agreed to track asks for the check-in. The draft asks the rest.
            "consented": pending.consented
            or bool(scores or conflicts)
            or (
                bool(DIRECT_REQUEST.match(message))
                if first
                else decision.mood_consent == "yes" or bool(ASSENT.fullmatch(message))
            ),
            "feeling": own_words(decision.mood_feeling, [message]) or pending.feeling,
            "label": own_words(decision.mood_label, [message]) or pending.label,
            "context": "\n".join(filter(None, [context, *extra]))[:1500] or None,
            "asking": None,
        }
        | {FIELDS[key][0]: value for key, value in scores.items()}
        | {FIELDS[key][0]: None for key in conflicts}
        | {FIELDS[key][0]: None for key in decision.remove if key in FIELDS}
        | {key: None for key in decision.remove if key in {"feeling", "context"}}
    )
    if not pending.consented:
        return (
            pending,
            WaveReply(
                message="Would you like to record that as today’s mood check-in?",
                waiting=True,
                can_skip=True,
                offer=mood_consent_offer(),
            ),
            "wave_mood_consent_pending",
        )
    if conflicts:
        measure, values = next(iter(conflicts.items()))
        pending.asking = measure
        return (
            pending,
            WaveReply(
                message=f"You mentioned {listed([str(value) for value in values])} "
                f"for your {names([measure])}. "
                "Which one should I use?",
                waiting=True,
                can_skip=True,
            ),
            "wave_mood_rating_pending",
        )
    if config.scale and pending.value is None:
        pending.asking = "mood"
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
    return pending, mood_draft(pending, agreed), "wave_confirmation_pending"


def mood_draft(pending: PendingWaveMood, agreed: list[MoodMeasurement]) -> WaveReply:
    missing = [
        key
        for key in agreed
        if getattr(pending, FIELDS[key][0]) is None and key not in pending.asked
    ]
    if missing:
        pending.asked = [*pending.asked, *missing]
        pending.asking = missing[0] if len(missing) == 1 else None
        prompt = want_to_add([f"your {names(missing)}, from 0 to 10"])
    elif not pending.context and not pending.asked_details:
        pending.asked_details = True
        prompt = f"{LOOKS_RIGHT} You can add anything about your day, too."
    else:
        prompt = LOOKS_RIGHT
    scores = [(FIELDS[key][1], getattr(pending, FIELDS[key][0])) for key in FIELDS]
    feeling = pending.feeling if pending.feeling != pending.label else None
    return draft_reply(
        "mood",
        "Mood check-in",
        pending.day,
        [
            ("Mood", pending.label if pending.value is None else None),
            *((label, None if value is None else f"{value}/10") for label, value in scores),
            ("How you felt", feeling),
            ("What was going on", pending.context),
        ],
        prompt,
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
            **{
                field: getattr(pending, field)
                for measure, (field, _) in FIELDS.items()
                if measure != "mood" and measure in action.settings.what_to_record
            },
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
