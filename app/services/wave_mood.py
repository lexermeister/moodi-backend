"""Collect a mood check-in in chat before creating or updating its saved entry."""

import re
from collections.abc import Sequence

from app.schemas.actions import ConfirmMoodEntryRequest, MoodAction, MoodEntry, MoodEntryValues
from app.schemas.agent import Outcome
from app.schemas.session_insights import MoodMeasurement
from app.schemas.wave import PendingWaveMood, WaveDecision, WaveReply
from app.services.actions import ActionConflictError, ActionService
from app.services.wave_draft import (
    LOOKS_RIGHT,
    add_words,
    draft_reply,
    left_out,
    own_words,
    want_to_add,
)
from app.services.wave_note import HEARD
from app.services.wave_ratings import (
    measures_named,
    only_ratings,
    read_ratings,
    scores_from_before,
)
from app.services.wave_response import LEFT_UNLOGGED, listed
from app.services.wave_ui import mood_consent_offer
from app.services.wave_words import asks_to_log, just_sharing, will_not_rate

DECLINE = re.compile(
    r"^(?:no(?: thanks| thank you)?|not (?:now|today|really)|nope|nah|maybe later)[.!]?$", re.I
)
ASSENT = re.compile(
    r"^(?:yes(?: please)?|yeah|yep|yup|sure|go ahead|please do|"
    r"(?:yes[, ]+)?(?:please )?(?:log|record|save|note) (?:it|that|this)(?: please)?)[.!]?$",
    re.I,
)
OFFER = "Would you like to record that as today’s mood check-in?"
RATE_AGAIN = "And how would you rate your mood for the whole day, from 0 to 10?"
NO_RATING = "That’s okay. A check-in needs that answer, so I haven’t logged one."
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


def told_so_far(pending: PendingWaveMood) -> dict:
    return pending.model_dump(
        include={"feeling", "context", *(field for field, _ in FIELDS.values())}
    )


def collect_mood(
    action: MoodAction,
    pending: PendingWaveMood,
    decision: WaveDecision,
    message: str,
    *,
    first: bool,
    said: Sequence[str] = (),
    may_offer: bool = True,
    heard: str | None = None,
    confirmed: bool = False,
    editing: bool = False,
    guided: bool = False,
) -> MoodCollection:
    """Add what this message says. `said` came before it, and `heard` is a short reply to it."""
    config = action.settings.configuration
    if confirmed and (pending.value is not None if config.scale else pending.label):
        return pending, None, "wave_mood_ready"
    if not first and (
        decision.mood_consent == "no" or (not pending.consented and DECLINE.fullmatch(message))
    ):
        return None, WaveReply(message=LEFT_UNLOGGED), "wave_left_unlogged"
    unanswered = pending.asking == "mood" if config.scale else not pending.label
    if (
        not first
        and pending.consented
        and unanswered
        and message
        and (will_not_rate(message) or (decision.skip_details and not asks_to_log(message)))
    ):
        return None, WaveReply(message=NO_RATING), "wave_left_unlogged"

    agreed = agreed_measures(action)
    current = {measure: getattr(pending, FIELDS[measure][0]) for measure in agreed}
    ratings = read_ratings(
        message,
        {
            "mood": decision.mood_value,
            "energy": decision.energy_value,
            "sleep_quality": decision.sleep_quality_value,
            "motivation": decision.motivation_value,
        },
        asking=pending.asking,
        current=current,
    )
    scores = {key: value for key, value in ratings.values.items() if key in agreed}
    if pending.correcting is not None and not (scores or ratings.conflicts):
        # They were asked which score to correct.
        meant = [key for key in measures_named(message) if key in agreed]
        if len(meant) == 1:
            scores = {meant[0]: pending.correcting}
    conflicts = {key: value for key, value in ratings.conflicts.items() if key in agreed}
    # A score alone is a request to track it, unless they say they only want to share.
    gave_scores = bool(scores or conflicts) and not just_sharing(message)
    # What they rated earlier in this chat is not asked again. The draft shows it to them.
    before = scores_from_before(list(said)) if first else {}
    scores = {key: value for key, value in before.items() if key in current} | scores
    # Only their own words go in. A reworded circumstance falls back to what they wrote.
    theirs = [*said, message] if first else [message]
    added = own_words(decision.mood_context, theirs)
    if decision.mood_context and not (added or pending.context or only_ratings(message)):
        added = message
    replace = editing or "context" in decision.remove
    context = add_words(pending.context, added, 1500, replace=replace)
    feeling = own_words(decision.mood_feeling, theirs)
    dropped = {
        "context": left_out("context", decision.remove, pending.context, added),
        "feeling": left_out("feeling", decision.remove, pending.feeling, feeling),
    }
    known = told_so_far(pending)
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
            or gave_scores
            or asks_to_log(message)
            or (not first and (decision.mood_consent == "yes" or bool(ASSENT.fullmatch(message)))),
            "feeling": feeling or pending.feeling,
            "label": own_words(decision.mood_label, theirs) or pending.label,
            "context": "\n".join(filter(None, [context, *extra]))[:1500] or None,
            "asking": None,
            "correcting": None,
        }
        | {FIELDS[key][0]: value for key, value in scores.items()}
        | {FIELDS[key][0]: None for key in conflicts}
        | {FIELDS[key][0]: None for key in decision.remove if key in FIELDS and key not in scores}
        | {key: None for key, gone in dropped.items() if gone}
    )
    if not pending.consented and not may_offer:
        return None, WaveReply(message=heard or HEARD), "wave_left_unlogged"
    if not pending.consented:
        return (
            pending,
            WaveReply(
                # Talking on is not an answer, and asking again would not make it one.
                message=OFFER if first else heard or HEARD,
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
    if ratings.unplaced:
        score, held = ratings.unplaced
        pending.correcting = score
        return (
            pending,
            WaveReply(
                message=f"Which one should be {score}, your "
                f"{' or your '.join(FIELDS[measure][1].lower() for measure in held)}?",
                waiting=True,
                can_skip=True,
            ),
            "wave_mood_rating_pending",
        )
    if config.scale and pending.value is None:
        if guided:
            return (
                pending,
                WaveReply(message="Let’s check in.", destination="mood", action_id=action.id),
                "wave_opened",
            )
        pending.asking = "mood"
        question = (
            f"Thinking about the whole day, how would you rate your mood from 0 "
            f"({config.scale.minimum_label}) to 10 ({config.scale.maximum_label})?"
        )
        return (
            pending,
            WaveReply(
                # They told more instead of answering, so the scale needs no second explanation.
                message=RATE_AGAIN if unanswered and told_so_far(pending) != known else question,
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
    reply = mood_draft(pending, agreed, skip=decision.skip_details)
    return pending, reply, "wave_confirmation_pending"


def mood_draft(
    pending: PendingWaveMood, agreed: list[MoodMeasurement], *, skip: bool = False
) -> WaveReply:
    missing = [
        key
        for key in agreed
        if getattr(pending, FIELDS[key][0]) is None and key not in pending.asked
    ]
    if missing:
        pending.asked = [*pending.asked, *missing]
        pending.asking = missing[0] if len(missing) == 1 else None
        prompt = want_to_add([f"your {names(missing)}, from 0 to 10"])
    elif not (pending.context or pending.asked_details or skip):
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
