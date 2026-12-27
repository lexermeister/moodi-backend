from collections import defaultdict
from collections.abc import Iterable
from datetime import date

from app.schemas.actions import Action, PracticeActionSettings
from app.schemas.pre_session_facts import ActionOutcome, MetricKey, MetricRating, MetricSeries

METRIC_FIELDS: tuple[tuple[MetricKey, str], ...] = (
    ("mood", "mood_value"),
    ("energy", "energy_value"),
    ("sleep_quality", "sleep_quality_value"),
    ("motivation", "motivation_value"),
)


def metric_series(entries: Iterable[tuple[date, dict]]) -> list[MetricSeries]:
    """Use the last recorded value per day, metric and comparable scale."""
    values: dict[MetricKey, dict[str, dict[date, int]]] = defaultdict(lambda: defaultdict(dict))
    for day, entry in entries:
        for metric, field in METRIC_FIELDS:
            value = entry.get(field)
            if value is None:
                continue
            scale = entry.get("scale_id") if metric == "mood" else metric
            if scale:
                values[metric][scale][day] = value
    series = []
    for metric, _ in METRIC_FIELDS:
        for number, (_, ratings) in enumerate(sorted(values[metric].items()), start=1):
            series.append(
                MetricSeries(
                    metric=metric,
                    number=number,
                    ratings=[
                        MetricRating(day=day, value=value) for day, value in sorted(ratings.items())
                    ],
                    rated_days=len(ratings),
                    low=min(ratings.values()),
                    high=max(ratings.values()),
                )
            )
    return series


def practice_title(settings: PracticeActionSettings) -> str:
    """What the app calls a practice on Home, in the summary and in Journey."""
    words = f"{settings.exact_task} {settings.technique or ''}".casefold()
    return "Practice breathing" if "breath" in words else "Practice relaxation"


def shown_title(action: Action) -> str:
    """The name the person knows an action by. A technique can be a whole instruction."""
    if action.type == "practise_relaxation_breathing":
        return practice_title(action.settings)
    title = action_outcome(action).title.strip()
    return title[:1].upper() + title[1:]


def action_outcome(action: Action) -> ActionOutcome:
    """Its title is part of what a saved report is matched by, so it stays. Show `shown_title`."""
    settings = action.settings
    match action.type:
        case "record_mood":
            title = "Record mood"
            scheduled = settings.cadence is not None
        case "do_enjoyable_or_meaningful_activity":
            title = settings.agreed_activity or "Do an enjoyable or meaningful activity"
            scheduled = bool(action.agreed_frequency or action.agreed_timing)
        case "practise_relaxation_breathing":
            title = settings.technique or "Practice breathing or relaxation"
            # The frequency field has a default. Only an explicitly saved timing is evidence.
            scheduled = bool(settings.timing)
        case "todo":
            title = action.title or settings.exact_task
            scheduled = bool(settings.due_date or action.agreed_timing)
    schedule = "recorded" if scheduled else "unknown"
    if action.type == "record_mood" and settings.duration_kind == "unscheduled":
        schedule = "unscheduled"
    return ActionOutcome(kind=action.type, title=title, schedule=schedule)
