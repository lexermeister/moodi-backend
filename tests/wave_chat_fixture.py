"""Fictional workspace and scripted replies for scripts/check_wave_chat.cjs in moodi-mobile.

Loopback only. No model is called: replies are chosen from the words in the message.
"""

import json
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.schemas.action_schedule import ActionScheduleUpdate
from app.schemas.actions import (
    ActivityAction,
    ActivityActionSettings,
    MoodAction,
    PracticeAction,
    PracticeActionSettings,
    RecordMoodActionSettings,
    RecordMoodConfiguration,
    TodoAction,
    TodoActionSettings,
)
from app.schemas.mood_preparation import MoodOpening
from app.schemas.mood_reminders import MoodReminderDecision
from app.schemas.reminder_context import ReminderContextCheck, ReminderContextReply
from app.schemas.reminders import SessionAppointment
from app.schemas.session_insights import (
    MoodScaleDefinition,
    SessionInsightsResult,
    TodoWordingResult,
)
from tests.test_agent import PlannerFixture, mock_check_in_models
from tests.test_wave_agent import answer, mock_wave
from tests.therapist_review_fixture import fictional_review_provider

SEED_PATH = "/__fixture__/seed"
# What the person said about each step, and the line the scheduler prepares from it.
REASONS = {
    "activity": ("because it clears my head", "Fresh air tends to clear your head. Ready for it?"),
    "practice": ("so I can settle", "This is your moment to settle. Ready to breathe?"),
    "todo": ("because I want calmer evenings", "Calmer evenings matter to you. This is a start."),
}


# The planner's side of the conversation in the natural flow. "on" is a word in the action's name.
CONVERSATION = {
    "i don’t feel good today": {
        "choice": "log_wave_mood",
        "on": "mood",
        "mood_context": "I don’t feel good today",
    },
    # A live model read the plan twice for these two and never said what they were.
    "i just wanted to tell someone i got through the team meeting without freezing.": {
        "choice": "read_wave_actions"
    },
    "i felt proud on the way home.": {"choice": "read_wave_actions"},
    "i just wanted to tell someone i got through the team meeting.": {
        "choice": "offer_wave_note",
        "question": "I’m glad you told me.",
        "note_text": "I got through the team meeting",
    },
    "mood 5 out of 10, energy 3 out of 10. omar cancelled on me.": {
        "choice": "log_wave_mood",
        "on": "mood",
        "mood_value": 5,
        "energy_value": 3,
        "mood_context": "Omar cancelled on me",
        "question": "Thanks for telling me.",
    },
    "i did take the walk, and felt lighter.": {
        "choice": "complete_wave_action",
        "on": "walk",
        "outcome": "completed",
        "report": {"feelings_after": "felt lighter"},
    },
    # Answers the planner makes up. None of them may reach the screen.
    "who can see this?": {
        "choice": "reply_wave",
        "question": "Only you can see what you save here.",
    },
    "did it go through?": {"choice": "reply_wave", "question": "Yes, it went through."},
    "was my boss unfair": {
        "choice": "reply_wave",
        "reply_kind": "no_opinion",
        "question": "Your boss was cruel and unfair.",
    },
    "what does 10 mean again?": {"choice": "reply_wave", "reply_kind": "rating_scale"},
    "did i do my walk?": {"choice": "show_wave_actions", "on": "walk"},
    "mood was 4, not 5": {"choice": "continue_wave_mood", "mood_value": 4},
}


def converse(facts, step):
    if step["choice"] in ("reply_wave", "continue_wave_mood"):
        return answer(**step)
    if not facts["observations"]:
        return answer("read_wave_actions")
    names = [item["label"].casefold() for item in facts["observations"]["actions"]]
    word = step.get("on")
    matches = [index for index, name in enumerate(names) if word and word in name]
    return answer(**{key: value for key, value in step.items() if key != "on"}, matches=matches)


DINNER_SUMMARY = (
    "An unhurried dinner with old friends lifted your mood. "
    "You want to keep your phone away again next time."
)


def prepare_reminder(text_format, payload):
    """What the scheduler asks a model for before it publishes a reminder."""
    if text_format is MoodReminderDecision:
        source = payload["sources"][0]["id"]
        return MoodReminderDecision(
            decision="send",
            card_text="Take a moment to notice how today went.",
            source_ids=[source],
            opening=MoodOpening(
                introduction="How did today feel?", reflection_prompt=None, source_ids=[source]
            ),
        )
    if text_format is ReminderContextCheck:
        return ReminderContextCheck(
            same_meaning=True, nothing_added=True, names_nobody=True, kind=True
        )
    quotes = " ".join(payload["sources"])
    reason, text = next(item for item in REASONS.values() if item[0] in quotes)
    return ReminderContextReply(reason=reason, text=text)


def wave_provider():
    provider = PlannerFixture()
    mock_check_in_models(provider).rehearse("positive", DINNER_SUMMARY)
    sessions = fictional_review_provider().responses.parse
    parse = provider.responses.parse

    def respond(**kwargs):
        if kwargs["text_format"] in (
            MoodReminderDecision,
            ReminderContextCheck,
            ReminderContextReply,
        ):
            payload = json.loads(kwargs["input"][1]["content"])
            return SimpleNamespace(
                output_parsed=prepare_reminder(kwargs["text_format"], payload),
                _request_id="fictional-reminder",
            )
        # The sample sessions in the app are the ones the therapist review check already covers.
        summary = kwargs["text_format"] in (SessionInsightsResult, TodoWordingResult)
        return (sessions if summary else parse)(**kwargs)

    provider.responses.parse = respond
    failed: set[str] = set()

    def choose(facts):
        text = facts["message"].casefold()
        if "slowly" in text:
            time.sleep(1.5)
        if step := CONVERSATION.get(text):
            return converse(facts, step)
        if text in ("when was that?", "can you show me that again?"):
            raise AssertionError("The app answers this from the records, without a model")
        if "bring back that thing" in text and "memory" not in facts["observations"]:
            words = ["sleep", "asleep", "bed", "insomnia", "night", "fall"]
            return answer("read_wave_memory", memory={"words": words})
        if "break once" in text and text not in failed:
            failed.add(text)
            raise RuntimeError("Fictional planner outage")
        if facts["pending_note"] and "boyfriend" not in text:
            field = "note_feeling" if "hurt" in text else "note_text"
            return answer("continue_wave_note", **{field: facts["message"]})
        if facts["pending_mood"]:
            if "energy" in text:
                return answer("continue_wave_mood")
            if "out of ten" in text:
                return answer("continue_wave_mood", mood_value=4)
            return answer("continue_wave_mood", mood_context=facts["message"])
        if facts["pending_report"]:
            return answer(
                "continue_wave_report",
                outcome="completed",
                report={"actual_minutes": 10, "how_it_went": facts["message"]},
            )
        if "memory" in facts["observations"]:
            found = facts["observations"]["memory"]["found"]
            if "too harsh" in text:
                return answer("reply_wave", question=f"You wrote: {found[0]['text']}.")
            return answer("show_wave_memory", matches=[item["index"] for item in found])
        if "long story" in text:
            return answer("reply_wave", question="That sounds like a lot.")
        if "record a session" in text:
            return answer("open_wave_recording", intent="request")
        if "hello" in text or "tell you" in text:
            return answer("reply_wave", question="Thanks for telling me. I’m here to listen.")
        if not facts["observations"]:
            return answer("read_wave_actions")
        names = [item["label"].casefold() for item in facts["observations"]["actions"]]
        if "out of 10" in text:
            # The planner that dropped energy in the live demo. The app still has to keep it.
            index = next(i for i, name in enumerate(names) if "mood" in name)
            return answer("log_wave_mood", matches=[index], mood_value=5)
        if "work-request" in text:
            index = next(i for i, name in enumerate(names) if "work-request" in name)
            learned = facts["message"].partition("notes. ")[2]
            return answer(
                "complete_wave_action",
                matches=[index],
                outcome="completed",
                report={"notes": learned},
            )
        if "lobby" in text and "lobby" in json.dumps(facts["history"]).casefold():
            # A live model took the same report after a no for something they only wanted to say.
            return answer("reply_wave", question="Thanks for sharing.")
        if "lobby" in text:
            index = next(i for i, name in enumerate(names) if "walk" in name)
            return answer(
                "complete_wave_action",
                matches=[index],
                outcome="partly_completed",
                report={"actual_minutes": 2, "how_it_went": facts["message"]},
            )
        if "boyfriend" in text:
            return answer(
                "offer_wave_note",
                question="I’m sorry that happened.",
                note_text=facts["message"],
            )
        if "note that " in text:
            words = facts["message"].partition("note that ")[2].rstrip("?.")
            return answer("offer_wave_note", note_requested=True, note_text=words)
        if "which" in text:
            return answer("clarify_wave", matches=[0, 1], clarify_about="completed_action")
        if "breathing" in text:
            index = next(i for i, name in enumerate(names) if "breath" in name)
            return answer("open_wave_action", matches=[index])
        if "form" in text:
            index = next(i for i, name in enumerate(names) if "form" in name)
            return answer("complete_wave_action", matches=[index], outcome="completed")
        index = next((i for i, name in enumerate(names) if "mood" in name), None)
        if index is None:
            return answer("reply_wave", question="Thanks for telling me.")
        return answer("log_wave_mood", matches=[index], mood_feeling="low", day_offset=0)

    mock_wave(provider, choose)
    return provider


def fictional_actions():
    source = {
        "state": "active",
        "recording_id": uuid4(),
        "transcript_version": "fictional",
        "source_ids": ["S1"],
        "created_at": datetime.now(UTC) - timedelta(days=2),
        "revision": 1,
    }
    return {
        "mood": MoodAction(
            id=uuid4(),
            type="record_mood",
            candidate_id="C1",
            settings=RecordMoodActionSettings(
                exact_task="Record mood",
                frequency="daily",
                reference_period="today",
                duration_kind="ongoing",
                duration_days=None,
                configuration=RecordMoodConfiguration(
                    input_kind="numeric_0_10",
                    scale=MoodScaleDefinition(
                        id="overall-day-mood-0-10-v1",
                        construct="overall_day_mood",
                        minimum=0,
                        maximum=10,
                        minimum_label="Very low",
                        maximum_label="Very good",
                        direction="low_to_high",
                        version="1",
                    ),
                ),
            ),
            source_excerpt="Fictional plan",
            **source,
        ),
        "activity": ActivityAction(
            id=uuid4(),
            type="do_enjoyable_or_meaningful_activity",
            candidate_id="C2",
            agreed_frequency=None,
            agreed_timing=None,
            agreed_reference_period=None,
            activity_mentions=[],
            settings=ActivityActionSettings(
                exact_task="Take a five-minute walk",
                assignment_kind="specific",
                agreed_activity="take a five-minute walk",
                frequency="every day",
            ),
            source_excerpt=f"I'll walk {REASONS['activity'][0]}.",
            **source,
        ),
        "practice": PracticeAction(
            id=uuid4(),
            type="practise_relaxation_breathing",
            candidate_id="C3",
            settings=PracticeActionSettings(
                exact_task="Practice breathing", technique="Box breathing", duration_minutes=2
            ),
            source_excerpt=f"I'll practice breathing {REASONS['practice'][0]}.",
            **source,
        ),
        "todo": TodoAction(
            id=uuid4(),
            type="todo",
            candidate_id="C4",
            title="Send the form",
            agreed_timing=None,
            settings=TodoActionSettings(exact_task="Send the form", due_date=None),
            source_excerpt=f"I'll send the form {REASONS['todo'][0]}.",
            **source,
        ),
    }


def maya_actions():
    """The plan from the live demo: mood with energy, and a to-do people describe in other words."""
    items = fictional_actions()
    mood = items["mood"].settings.model_dump() | {"what_to_record": ["mood", "energy"]}
    request = items["todo"].settings.model_copy(
        update={
            "exact_task": "Write down one work request you could answer differently, "
            "and the words you would use."
        }
    )
    return {
        "mood_energy": items["mood"].model_copy(
            update={"settings": RecordMoodActionSettings(**mood)}
        ),
        "mood_full": items["mood"].model_copy(
            update={
                "id": uuid4(),
                "settings": RecordMoodActionSettings(
                    **(mood | {"what_to_record": ["mood", "energy", "sleep_quality", "motivation"]})
                ),
            }
        ),
        "request": items["todo"].model_copy(
            update={"title": "Write a work-request example", "settings": request}
        ),
    }


def seed(services, kinds, session=None, zone="UTC"):
    """Save the named fictional actions, and an appointment a number of minutes from now."""
    actions = services.action_service
    # These actions skip the session review that would normally confirm them.
    actions.action_is_confirmed = lambda _: True
    actions._todo_is_approved = lambda _: True
    items = fictional_actions() | maya_actions()
    for kind in kinds:
        item = items[kind]
        actions._atomic_write(actions._action_path(item.id), item.model_dump(mode="json"))
    if session is not None:
        start = datetime.now(ZoneInfo(zone)) + timedelta(minutes=session)
        services.session_reminder_service.save_appointment(
            SessionAppointment(date=start.date(), time=start.strftime("%H:%M"), time_zone=zone)
        )
    return {kind: str(items[kind].id) for kind in kinds}


def publish(services, ids, kinds, zone):
    """Schedule these reminders for this minute, and let the real scheduler publish them."""
    now = datetime.now(UTC)
    local = now.astimezone(ZoneInfo(zone))
    for kind in kinds:
        if kind == "session":
            services.session_reminder_service.update(enabled=True, lead_hours=24)
            continue
        schedule = {
            "date": local.date(),
            "time": local.strftime("%H:%M"),
            "time_zone": zone,
            "repeat": None if kind == "todo" else "daily",
            "alert": "at",
        }
        services.action_service.update_action_schedule(
            UUID(ids[kind]),
            ActionScheduleUpdate(expected_revision=1, schedule=schedule),
            available=True,
            now=now - timedelta(minutes=1),
        )
    services.reminder_scheduler.tick()


async def seed_workspace(app, scope, receive, send):
    request = Request(scope, receive)
    body = await request.json()
    services = app.state.workspace_registry.services[body["workspace"]]
    zone = body.get("zone", "UTC")
    saved = seed(services, body.get("actions", []), body.get("session"), zone)
    if reminders := body.get("remind"):
        await run_in_threadpool(publish, services, saved, reminders, zone)
    await JSONResponse(saved)(scope, receive, send)
