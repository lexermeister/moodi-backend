"""Offline provider for Maya's week. Every word it returns is written here, not by a live model.

It quotes the real transcript, so the normal pipeline still checks the evidence, dates and wording.
"""

import inspect
import json
import re
from datetime import date, timedelta
from types import SimpleNamespace

from app.schemas.mood_preparation import MoodOpening, MoodReason
from app.schemas.mood_reminders import MoodReminderDecision
from app.schemas.pre_session_insights import GeneratedPreSessionBrief
from app.schemas.reminder_context import ReminderContextCheck, ReminderContextReply
from app.schemas.session_insights import (
    InsightBullet,
    InsightFact,
    InsightSection,
    NextSession,
    PracticeCandidate,
    RecordMoodCandidate,
    SessionInsightsResult,
    SuggestedSchedule,
    TodoCandidate,
    TodoWording,
    TodoWordingResult,
)
from app.services import demo_week
from app.services.demo_transcripts import (
    BREATHING_DAYS,
    NEXT_SESSION_DAYS,
    NEXT_SESSION_TIME,
    maya_todo_day,
)
from app.services.session_insights import _default_mood_configuration
from tests.test_agent import PlannerFixture, mock_check_in_models
from tests.test_wave_agent import answer, mock_wave

WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
MOOD = "every evening at nine"
BREATHING = "Five minutes at half past nine in the evening, so I can settle before I go to bed."
EMAIL = (
    "I'll email my manager and ask which deadline comes first, so I can focus on the right thing."
)
TODO_TITLE = "Ask which deadline comes first"
TECHNIQUE = "Box breathing"
TAKEAWAYS = (
    "When you’re low, the harder moments come back first and the easier ones are easy to miss.",
    "Asking a question isn’t the same as failing.",
)
AGREED = (
    "Rate your whole day from 0 to 10 every evening, with a short note if something stands out.",
    "Do five minutes of box breathing on four evenings, so you can settle before you go to bed.",
    "Email your manager to ask which deadline comes first, so you can focus on the right thing.",
)
NEXT_TIME = ("Your mood through the week, the tension ratings, and how it went with your manager.",)
MEET_AGAIN = "We'll meet again on"
AGREED_TO_MEET = "It does. At least this time we won't be starting from nothing."
REMINDERS = {
    "so I can settle before I go to bed": "A little quiet before you turn in.",
    "so I can focus on the right thing": "One question could make the first step clearer.",
}
MOOD_CARD = "A minute for today, so the okay parts count too."
NUMBERS = ("zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
MOOD_INTRODUCTION = "You wanted a record of the ordinary days as well as the hard ones."
MOOD_LATER = "Picking up from your last check-in."


def meeting_point(day: date) -> str:
    return f"Meet {day:%A}, {day:%B} {day.day}, {day.year}, at 4 p.m."


def session_summary(data: dict) -> SessionInsightsResult:
    segments = data["segments"]
    day = date.fromisoformat(data["session_date"])

    def said(*quotes: str) -> list[str]:
        """Point at the turns that hold these words. The real validator checks them again."""
        return [
            next(segment["id"] for segment in segments if quote in segment["text"])
            for quote in quotes
        ]

    meeting = day + timedelta(days=NEXT_SESSION_DAYS)
    breathing_days = [day + timedelta(days=days) for days in BREATHING_DAYS]
    common = {"state": "review_ready", "actor": "client"}
    facts = [
        InsightFact(
            id="F1",
            kind="client_report",
            text=TAKEAWAYS[0],
            source_ids=said("When I'm low, I can only find the low bits"),
        ),
        InsightFact(
            id="F2",
            kind="client_report",
            text=TAKEAWAYS[1],
            source_ids=said("asking a question isn't the same as failing"),
        ),
        InsightFact(
            id="F3",
            kind="decision",
            text=NEXT_TIME[0],
            source_ids=said("Next time, let's look at your mood through the week"),
        ),
        InsightFact(
            id="F4",
            kind="decision",
            text=meeting_point(meeting),
            source_ids=said(MEET_AGAIN),
        ),
    ]
    candidates = [
        RecordMoodCandidate(
            id="C1",
            type="record_mood",
            exact_task="Rate your mood for the whole day and add a short note if you want to",
            source_excerpt="Every evening, weekends too.",
            frequency="Every evening",
            timing="Nine in the evening",
            reference_period="whole day",
            start_date=day,
            end_date=None,
            configuration=_default_mood_configuration(),
            unknowns=[],
            source_ids=said("Every evening, weekends too.", MOOD),
            suggested_schedule=SuggestedSchedule(
                date=day,
                time="21:00",
                time_zone=None,
                time_required=True,
                days=list(WEEKDAYS),
                duration_days=None,
            ),
            **common,
        ),
        PracticeCandidate(
            id="C2",
            type="practise_relaxation_breathing",
            exact_task="Breathe in, hold, breathe out, hold, four seconds each",
            technique=TECHNIQUE,
            duration_minutes=5,
            limits="Stop and breathe normally if it feels uncomfortable",
            frequency="Four evenings",
            timing="Half past nine in the evening",
            source_excerpt=BREATHING,
            source_ids=said(BREATHING, "So that's five minutes of box breathing"),
            suggested_schedule=SuggestedSchedule(
                date=day,
                time="21:30",
                time_zone=None,
                time_required=True,
                days=[WEEKDAYS[item.weekday()] for item in breathing_days],
                duration_days=None,
            ),
            **common,
        ),
        TodoCandidate(
            id="C3",
            type="todo",
            title=TODO_TITLE,
            exact_task="Email my manager and ask which deadline comes first",
            timing=f"By {maya_todo_day(day):%A}, {maya_todo_day(day):%B} {maya_todo_day(day).day}",
            source_excerpt=EMAIL,
            source_ids=said(EMAIL, "I'll look at my calendar and pick a time later"),
            suggested_schedule=SuggestedSchedule(
                date=maya_todo_day(day), time=None, time_zone=None, duration_days=None
            ),
            **common,
        ),
    ]
    return SessionInsightsResult(
        session_id=data["session_id"],
        source_version=data["source_version"],
        status="draft",
        coverage_note=None,
        primary_variant="P01",
        secondary_variant=None,
        selection_note="Planning small steps after a hard week.",
        facts=facts,
        action_candidates=candidates,
        sections=[
            InsightSection(
                key="key_takeaways",
                heading="Key takeaways",
                bullets=[
                    InsightBullet(text=text, fact_ids=[fact], candidate_ids=[], module=None)
                    for text, fact in zip(TAKEAWAYS, ("F1", "F2"), strict=True)
                ],
            ),
            InsightSection(
                key="agreements",
                heading="What you agreed",
                bullets=[
                    InsightBullet(text=text, fact_ids=[], candidate_ids=[item.id], module=None)
                    for text, item in zip(AGREED, candidates, strict=True)
                ],
            ),
            InsightSection(
                key="next_time",
                heading="For next time",
                bullets=[
                    InsightBullet(text=text, fact_ids=[fact], candidate_ids=[], module=None)
                    for text, fact in ((NEXT_TIME[0], "F3"), (meeting_point(meeting), "F4"))
                ],
            ),
        ],
        review_flags=[],
        next_session=NextSession(
            date=meeting,
            time=NEXT_SESSION_TIME,
            source_excerpt=MEET_AGAIN,
            source_ids=said(MEET_AGAIN, AGREED_TO_MEET),
        ),
    )


def todo_wording(data: dict) -> TodoWordingResult:
    [task] = data["tasks"]
    source = next(turn for turn in task["nearby_turns"] if turn["text"] == EMAIL)
    return TodoWordingResult(
        tasks=[
            TodoWording(
                candidate_id=task["candidate_id"],
                decision="keep",
                title=TODO_TITLE,
                brief="Email your manager and ask which deadline comes first.",
                points=[{"label": "Keep in mind", "text": "One question, no long explanation."}],
                behavior_source_id=source["id"],
                behavior_excerpt="I'll email my manager and ask which deadline comes first",
            )
        ]
    )


def brief(data: dict) -> GeneratedPreSessionBrief:
    """Words for the report. Its numbers, chart and outcomes come from the saved records."""
    ids: dict[str, list[str]] = {}
    for item in data["evidence"]:
        ids.setdefault(item["kind"], []).append(item["id"])
    sections = [
        {
            "key": "last_session",
            "text": None,
            "bullets": [
                "The harder moments were the first to come back when you looked at the week.",
                "You agreed on an evening check-in, box breathing on some evenings, and one "
                "question for your manager.",
            ],
            "evidence_ids": ids["reviewed_recap"],
        }
    ]
    done = [*ids.get("todo_outcome", []), *ids.get("practice", [])]
    if done:
        sections.append(
            {
                "key": "since_last_session",
                "text": "You asked your manager which deadline comes first. Breathing before "
                "bed eased your tension on most evenings, and one was cut short by a call.",
                "bullets": [],
                "evidence_ids": done,
            }
        )
    if ids.get("check_in"):
        # A real model may repeat what someone wrote, so this one does.
        own = [
            f"You wrote “{item['context']}”."
            for item in data["evidence"]
            if item["kind"] == "check_in"
            and item.get("context")
            and item["context"] not in inspect.getsource(demo_week)
        ]
        varied = "Your days varied. You noticed more okay days than you would have guessed."
        sections.append(
            {
                "key": "mood",
                "text": " ".join([*own, varied]),
                "bullets": [],
                "evidence_ids": ids["check_in"],
            }
        )
    points = [
        ("You asked your manager your question. What was it like to ask?", "todo_outcome"),
        ("One breathing practice stopped early. What was going on that evening?", "practice"),
        ("What was different about the easier days?", "check_in"),
    ]
    return GeneratedPreSessionBrief.model_validate(
        {
            "sections": sections,
            "discussion": [
                {"text": text, "evidence_ids": ids[kind][:3]}
                for text, kind in points
                if kind in ids
            ],
        }
    )


def reminder(kind: type, data: dict):
    if kind is MoodReminderDecision:
        source = data["sources"][0]["id"]
        # The reason is a takeaway she reviewed. No action links to it.
        why = None
        if not data["brief_source_ids"]:
            why = next(
                MoodReason(source_id=item["id"], quote=item["data"]["text"])
                for item in data["sources"]
                if item["id"] in data["reason_source_ids"]
                and item["data"].get("section") == "key_takeaways"
            )
        opening = MoodOpening(
            introduction=MOOD_INTRODUCTION if why else MOOD_LATER,
            reflection_prompt="How did today feel overall?",
            source_ids=[why.source_id] if why else data["required_brief_source_ids"] or [source],
        )
        return MoodReminderDecision(
            decision="send",
            card_text=MOOD_CARD,
            source_ids=[source],
            reason=None if data["opening_already_saved"] else why,
            opening=None if data["opening_already_saved"] else opening,
        )
    if kind is ReminderContextCheck:
        return ReminderContextCheck(
            same_meaning=True, nothing_added=True, names_nobody=True, kind=True
        )
    quotes = " ".join(data["sources"])
    reason = next((item for item in REMINDERS if item in quotes), None)
    return ReminderContextReply(reason=reason, text=REMINDERS.get(reason))


def choose(facts: dict):
    """The planner's side of the check-in the presenter logs through Wave, and of two questions."""
    said = facts["message"].casefold()
    if "focus on today" in said:
        # What the live model did in the rehearsal: a question, with the screen it sounds like.
        return answer("open_wave_brief", intent="question", plan_question="day")
    if "remind me what" in said:
        return answer("show_wave_memory", intent="question", plan_question="day")
    if "get me ready" in said:
        return answer("open_wave_brief", intent="request")
    if facts["pending_mood"]:
        return answer("continue_wave_mood", mood_context=facts["message"])
    if not facts["observations"]:
        return answer("read_wave_actions")
    names = [item["label"].casefold() for item in facts["observations"]["actions"]]
    mood = next((index for index, name in enumerate(names) if "mood" in name), None)
    score, _, note = facts["message"].partition(". ")
    said = re.findall(r"\w+", score.casefold())
    rating = next((word for word in said if word in NUMBERS or word.isdigit()), None)
    if mood is not None and rating:
        return answer(
            "log_wave_mood",
            matches=[mood],
            mood_value=int(rating) if rating.isdigit() else NUMBERS.index(rating),
            mood_context=note.removesuffix(".") or None,
            day_offset=0,
        )
    return answer("reply_wave", question="Thanks for telling me. I’m here to listen.")


def maya_provider() -> PlannerFixture:
    provider = PlannerFixture()
    mock_check_in_models(provider).summary = {"text": "Lunch outside helped a little."}
    parse = provider.responses.parse
    provider.requests = []

    def respond(**kwargs):
        kind = kwargs["text_format"]
        provider.requests.append(kind.__name__)
        content = kwargs["input"][1]["content"]
        if kind is SessionInsightsResult:
            data = json.loads(content.split("\n", 1)[1])
            if not any(EMAIL in segment["text"] for segment in data["segments"]):
                return parse(**kwargs)
            output = session_summary(data)
        elif kind is TodoWordingResult:
            output = todo_wording(json.loads(content))
        elif kind is GeneratedPreSessionBrief:
            output = brief(json.loads(content))
        elif kind in (MoodReminderDecision, ReminderContextCheck, ReminderContextReply):
            output = reminder(kind, json.loads(content))
        else:
            return parse(**kwargs)
        return SimpleNamespace(output_parsed=output, _request_id="fictional-maya")

    provider.responses.parse = respond
    mock_wave(provider, choose)
    return provider
