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
    evidence = data["evidence"]
    insights = []

    def linked(kind):
        return [item for item in evidence if item["kind"] == kind and item.get("agreement_ids")]

    def add_homework(records, text):
        if records:
            agreement = records[0]["agreement_ids"][0]
            related = [item["id"] for item in records if agreement in item["agreement_ids"]][:5]
            insights.append(
                {
                    "kind": "homework",
                    "agreement_id": agreement,
                    "evidence_ids": [agreement, *related],
                    "text": text,
                }
            )

    # The fictional provider follows the real action linkage and outcome fields. The manager
    # result is only stated when the patient actually logged it in their demo week.
    todo = linked("todo_outcome")
    if todo:
        latest = max(todo, key=lambda item: item["recorded_at"])
        text = "You recorded the outcome of asking your manager which deadline comes first."
        if latest.get("outcome") == "completed" and latest.get("notes") == demo_week.TODO_NOTE:
            text = (
                "You asked your manager which deadline comes first. "
                "You reported that the report comes first and the slides can wait."
            )
        add_homework([latest], text)
    practice = linked("practice")
    if practice:
        stopped = [item for item in practice if item.get("outcome") == "stopped_early"]
        completed = [item for item in practice if item.get("outcome") == "completed"]
        text = "You recorded how your planned breathing practice went."
        eased = [
            item
            for item in completed
            if item.get("tension_before") is not None
            and item.get("tension_after") is not None
            and item["tension_after"] < item["tension_before"]
        ]
        if eased and stopped and any("phone rang" in (item.get("notes") or "") for item in stopped):
            text = (
                "You recorded lower tension after completed breathing practices, "
                "while a phone call interrupted one practice."
            )
        add_homework([*eased, *stopped] or practice, text)
    check_ins = linked("check_in")
    own = [
        item
        for item in check_ins
        if item.get("context") and item["context"] not in inspect.getsource(demo_week)
    ]
    if check_ins:
        text = (
            "You used the agreed evening check-ins to record how the day felt, "
            "including easier and harder moments."
        )
        if own:
            text = "You used the agreed mood check-in to reflect on your day."
            if any("lunch outside helped" in (item.get("context") or "").lower() for item in own):
                text += " You noted that having lunch outside helped."
            elif any(
                item.get("context") == "Rode my bike along the canal and called Aunt Iris"
                for item in own
            ):
                text += " You went cycling along the canal and called a relative."
        add_homework(own or check_ins, text)
    # New, evidence-grounded observations rather than restating finished homework.
    discussion = []
    used = set()

    def topic(records, text):
        supporting = [item["id"] for item in records if item["id"] not in used]
        if supporting:
            used.update(supporting)
            discussion.append({"text": text, "evidence_ids": supporting})

    after_hours = [
        item
        for item in check_ins
        if any(
            word in (item.get("context") or "")
            for word in ("laptop again after dinner", "late request")
        )
    ]
    bedtime = [item for item in practice if "without my email" in (item.get("notes") or "")]
    if after_hours and bedtime:
        topic(
            [after_hours[0], bedtime[0]],
            "You recorded difficulty switching off from work on a harder day, but also "
            "an evening when you went to bed without checking email. What helped you switch off?",
        )
    elif after_hours:
        topic(
            [after_hours[0]],
            "You recorded difficulty switching off from work on a harder day. "
            "What made it difficult to disengage from work that day?",
        )
    elif bedtime:
        topic(
            [bedtime[0]],
            "You recorded an evening when you went to bed without checking email. "
            "What helped you switch off that evening?",
        )
    skipped_lunch = [item for item in check_ins if "skipped lunch" in (item.get("context") or "")]
    outside_lunch = [
        item
        for item in check_ins
        if any(
            word in (item.get("context") or "").lower()
            for word in ("lunch outside helped", "ate lunch outside")
        )
    ]
    coffee = [
        item
        for item in check_ins
        if "met a friend for coffee" in (item.get("context") or "").lower()
    ]
    easier = [item for item in check_ins if "more okay days" in (item.get("context") or "")]
    if skipped_lunch and outside_lunch:
        topic(
            [skipped_lunch[0], outside_lunch[0]],
            "You felt flat on a day when you skipped lunch, and noted feeling better "
            "after lunch outside on another day. Is taking a break easier on some workdays?",
        )
    elif coffee and easier:
        topic(
            [coffee[0], easier[0]],
            "You were glad you met a friend for coffee despite almost cancelling, and "
            "your notes showed more okay days than you expected. What made that visit possible?",
        )
    elif easier:
        topic(
            [easier[0]],
            "Looking back at your notes, you noticed more okay days than you had expected. "
            "It may be worth revisiting how you remember the harder and easier moments.",
        )
    return GeneratedPreSessionBrief.model_validate(
        {
            "sections": sections,
            "key_insights": insights,
            "discussion": discussion,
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
