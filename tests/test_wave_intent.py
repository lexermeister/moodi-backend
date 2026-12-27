"""A message that mentions a session, a therapist or a reminder is not a request to open one.

The planner is scripted, so these tests are about what the app does with a decision, including the
wrong ones. Whether a live model makes the right decision is what `scripts/evaluate_wave.py` is for.
"""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest

from app.schemas.action_schedule import ActionSchedule
from app.schemas.actions import TodoOccurrenceCompletion
from app.schemas.session_insights import WEEKDAYS
from app.schemas.wave import WaveDecision
from app.services.wave_agent import RECALLED
from tests.test_agent import guest
from tests.test_wave_agent import answer
from tests.test_wave_memory import TODAY, records
from tests.test_wave_offers import Chat, planner
from tests.wave_chat_fixture import fictional_actions

ZONE = "Europe/Belgrade"
PLACES = {
    "open_wave_recording": ("recording", "Record a session"),
    "open_wave_review": ("review", "Open my latest session"),
    "open_wave_brief": ("brief", "Prepare for session"),
    "open_wave_reminders": ("reminders", "Open reminders"),
}
# A question or a remark, and the place its words could be mistaken for.
MENTIONS = [
    ("What should I focus on today, based on my therapy session?", "open_wave_brief"),
    ("what does my therapist want me to do today", "open_wave_brief"),
    ("From what we agreed on Sunday, what’s on for tonight?", "open_wave_review"),
    ("Is there anything to do before I see her next?", "open_wave_brief"),
    ("Do I get a reminder for the breathing?", "open_wave_reminders"),
    ("My session ran over today and I missed the bus.", "open_wave_review"),
    ("I keep thinking about what she said when we recorded it.", "open_wave_recording"),
]
REQUESTS = [
    ("Help me get ready for my next session", "open_wave_brief"),
    ("can you open my session prep?", "open_wave_brief"),
    ("Let’s record today’s session", "open_wave_recording"),
    ("Show me the summary from last time", "open_wave_review"),
    ("Take me to my reminders", "open_wave_reminders"),
]


def day_name(day):
    return f"{day:%A}, {day:%B} {day.day}" + (f", {day.year}" if day.year != TODAY.year else "")


def planned(item, first=TODAY, time=None, days=(), title=None):
    """The same fictional action, on the days and at the time the person confirmed."""
    schedule = ActionSchedule(date=first, time=time, time_zone=ZONE, days=list(days))
    changes = {"schedule": schedule}
    if title:
        settings = item.settings.model_copy(update={"exact_task": title, "due_date": first})
        changes |= {"title": title, "settings": settings}
    return item.model_copy(update=changes)


def evening_plan(records):
    """Two things for tonight and one for later in the week."""
    items = fictional_actions()
    today = WEEKDAYS[TODAY.weekday()]
    return records.plan(
        planned(items["mood"], time="21:00", days=WEEKDAYS),
        planned(items["practice"], time="21:30", days=[today]),
        planned(items["todo"], TODAY + timedelta(days=3), "10:30", title="Call the dentist"),
    )


def show(*matches, about="day", **more):
    return answer(
        "show_wave_actions",
        intent="question",
        matches=list(matches),
        plan_question=about,
        **more,
    )


def on(kind, decision):
    """The decision with the index this kind of action had in what the planner was shown."""

    def choose(facts):
        [index] = [
            item["index"] for item in facts["observations"]["actions"] if item["kind"] == kind
        ]
        return decision.model_copy(update={"matches": [index]})

    return choose


def asked(records, message, *steps):
    """Send one message in a new chat. Return its reply and what the planner was given."""
    steps = iter(steps)

    def choose(facts):
        step = next(steps)
        return step(facts) if callable(step) else step

    calls = records.use(choose)
    before = len(calls)
    chat = Chat(records.client)
    reply = chat.say(message)
    return reply, calls[before:], chat


def buttons(reply):
    offer = reply["offer"]
    return [(item["label"], item["destination"]) for item in offer["choices"]] if offer else []


# --- Opening something ----------------------------------------------------------------------------


@pytest.mark.parametrize(("message", "mistake"), MENTIONS)
def test_a_mention_never_leaves_the_chat(records, message, mistake):
    """The planner makes the mistake from the review, sees the plan, and corrects itself."""
    evening_plan(records)
    reply, calls, _ = asked(records, message, answer(mistake, intent="question"), show())
    assert reply["destination"] is None
    assert "9:00 PM" in reply["message"]
    # It chose again with the plan in view and was told that nothing was opened.
    assert [item["label"] for item in calls[1]["observations"]["actions"]]
    assert calls[1]["observations"]["not_opened"] == mistake
    assert len(calls) == 2


@pytest.mark.parametrize("intent", ["question", "report", "conversation"])
@pytest.mark.parametrize(("message", "mistake"), MENTIONS)
def test_a_planner_that_insists_only_gets_a_button(records, message, mistake, intent):
    evening_plan(records)
    wrong = answer(mistake, intent=intent)
    reply, calls, _ = asked(records, message, wrong, wrong)
    place, label = PLACES[mistake]
    assert (reply["destination"], reply["changed"], reply["failed"]) == (None, False, False)
    assert buttons(reply) == [(label, place)]
    assert len(calls) == 2


@pytest.mark.parametrize("intent", ["unclear", None])
@pytest.mark.parametrize("place", PLACES)
def test_an_unclear_message_gets_a_button_and_no_screen(records, place, intent):
    evening_plan(records)
    reply, calls, _ = asked(records, "my next session", answer(place, intent=intent))
    assert reply["destination"] is None
    assert buttons(reply) == [(PLACES[place][1], PLACES[place][0])]
    assert len(calls) == 1


@pytest.mark.parametrize(("message", "place"), REQUESTS)
def test_a_request_still_opens_at_once(records, message, place):
    evening_plan(records)
    reply, calls, _ = asked(records, message, answer(place, intent="request"))
    assert reply["destination"] == PLACES[place][0]
    assert reply["offer"] is None and len(calls) == 1


def test_a_planner_can_still_find_that_it_was_a_request(records):
    evening_plan(records)
    reply, _, _ = asked(
        records,
        "could we look at my session prep?",
        answer("open_wave_brief", intent="question"),
        answer("open_wave_brief", intent="request"),
    )
    assert reply["destination"] == "brief"


def test_a_question_about_an_action_does_not_start_it(records):
    evening_plan(records)
    reply, _, _ = asked(
        records,
        "What is the breathing one again?",
        answer("read_wave_actions", intent="question"),
        on("practice", answer("open_wave_action", intent="question", plan_question="how")),
    )
    assert (reply["destination"], reply["waiting"]) == (None, False)
    assert "2 minutes" in reply["message"]


@pytest.mark.parametrize("intent", ["question", "conversation", "unclear", None])
def test_a_reminder_changes_only_when_they_ask_for_it(records, intent):
    mood, practice, todo = evening_plan(records)
    before = records.actions.load_action(practice.id)
    reply, _, _ = asked(
        records,
        "Would ten be better for the breathing?",
        answer("read_wave_reminders", intent=intent),
        on("practice", answer("update_wave_reminder", intent=intent, time="22:00")),
    )
    assert records.actions.load_action(practice.id) == before
    assert not reply["changed"] and reply["receipt"] is None


def test_what_someone_wants_is_decided_before_the_operation():
    """Structured output is written in order, so the operation follows from the meaning."""
    fields = list(WaveDecision.model_json_schema()["properties"])
    assert fields[:3] == ["intent", "plan_question", "choice"]


# --- Answering from the plan ----------------------------------------------------------------------


READ = answer("read_wave_actions", intent="question")


def test_today_is_told_with_times_and_what_is_later(records):
    evening_plan(records)
    reply, _, _ = asked(records, MENTIONS[0][0], READ, show())
    later = day_name(TODAY + timedelta(days=3))
    assert reply["message"] == (
        "You have two things for today: your mood check-in at 9:00 PM and your breathing "
        f"practice at 9:30 PM for 2 minutes. Later: “Call the dentist” on {later} at 10:30 AM."
    )
    assert buttons(reply) == [("Check in now", "mood"), ("Practice now", "practice")]
    assert reply["waiting"] is False


def test_the_answer_follows_another_plan_too(records):
    """Nothing here is about one person's week."""
    items = fictional_actions()
    records.plan(
        planned(items["activity"], time="07:15", days=WEEKDAYS),
        planned(items["practice"], TODAY + timedelta(days=1), "18:00", days=WEEKDAYS),
        items["todo"],
    )
    reply, _, _ = asked(records, "Anything on for me today?", READ, show())
    assert reply["message"] == (
        "You have one thing for today: “Take a five-minute walk” at 7:15 AM. "
        "Later: your breathing practice tomorrow at 6:00 PM for 2 minutes. "
        "With no set day: “Send the form”."
    )
    assert buttons(reply) == [("Open activity", "activity")]


def test_a_day_with_nothing_on_it_says_so(records):
    items = fictional_actions()
    records.plan(planned(items["todo"], TODAY + timedelta(days=2), title="Call the dentist"))
    reply, _, _ = asked(records, "What’s on today?", READ, show())
    assert reply["message"] == (
        "Nothing is set for today. "
        f"Later: “Call the dentist” by {day_name(TODAY + timedelta(days=2))}."
    )
    assert buttons(reply) == []


def test_what_is_logged_is_not_offered_again(records):
    mood, practice, _ = evening_plan(records)
    records.check_in(mood, days=0, mood_value=6)
    records.attempt(practice, days=0, outcome="stopped_early")
    reply, _, _ = asked(records, "What’s left for today?", READ, show())
    assert reply["message"].startswith(
        "Nothing else is set for today. You’ve already logged your mood check-in and your "
        "breathing practice (stopped early)."
    )
    assert buttons(reply) == []


def test_an_old_to_do_is_overdue_and_not_for_today(records):
    items = fictional_actions()
    late = TODAY - timedelta(days=2)
    records.plan(planned(items["todo"], late, title="Call the dentist"))
    reply, _, _ = asked(records, "What do I need to do?", READ, show())
    assert f"“Call the dentist” was due on {day_name(late)} and is still open." in reply["message"]


@pytest.mark.parametrize("wanted", [{"day_offset": 1}, {"todo_date": TODAY + timedelta(days=1)}])
def test_another_day_is_answered_for_that_day(records, wanted):
    evening_plan(records)
    reply, _, _ = asked(records, "And tomorrow?", READ, show(**wanted))
    assert reply["message"] == ("You have one thing for tomorrow: your mood check-in at 9:00 PM.")
    # Tomorrow's check-in cannot be filled in today.
    assert buttons(reply) == []


def test_when_and_how_are_answered_for_one_action(records):
    evening_plan(records)
    reply, _, _ = asked(records, "When’s the breathing?", READ, on("practice", show(about="when")))
    assert reply["message"].startswith("Your breathing practice is set for today at 9:30 PM")
    reply, _, _ = asked(records, "What do I do for it?", READ, on("practice", show(about="how")))
    assert reply["message"] == (
        "What you agreed for your breathing practice: “Practice breathing”, for 2 minutes."
    )
    assert buttons(reply) == [("Practice now", "practice")]


def test_a_question_that_needs_advice_still_gets_what_they_agreed(records):
    evening_plan(records)
    advice = answer(
        "reply_wave",
        intent="question",
        reply_kind="no_opinion",
        question="Yes, skip it tonight.",
    )
    reply, _, _ = asked(
        records, "Should I skip the breathing if I’m tired?", READ, on("practice", advice)
    )
    assert reply["message"] == (
        "I can’t tell you what’s right for you there. What you agreed for your breathing "
        "practice: “Practice breathing”, for 2 minutes."
    )
    assert "skip it" not in reply["message"]


def test_a_side_question_leaves_the_draft_as_it_was(records):
    evening_plan(records)
    when = on("practice", show(about="when"))
    steps = iter([READ, answer("log_wave_mood", intent="request", mood_value=4), READ, when])

    def choose(facts):
        step = next(steps)
        return step(facts) if callable(step) else step

    records.use(choose)
    chat = Chat(records.client)
    draft = chat.say("Log my mood as 4 out of 10")["draft"]
    reply = chat.say("When’s my breathing tonight?")
    assert reply["message"].startswith("Your breathing practice is set for today at 9:30 PM")
    assert reply["draft"] == draft
    assert [item["id"] for item in reply["offer"]["choices"]] == ["save", "edit", "discard"]


# --- A to-do that repeats -------------------------------------------------------------------------

PLANTS = "Water the plants"
EVERY_DAY = {"days": list(WEEKDAYS)}


def chore(first=TODAY - timedelta(days=14), completions=(), **schedule):
    """A to-do on the saved schedule given here, already finished on `completions`."""
    item = planned(fictional_actions()["todo"], first, title=PLANTS)
    schedule = {"time": "08:30", **schedule}
    done = [
        TodoOccurrenceCompletion(local_date=day, completed_at=datetime.now(UTC))
        for day in completions
    ]
    return item.model_copy(
        update={
            "schedule": ActionSchedule(date=first, time_zone=ZONE, **schedule),
            "occurrence_completions": done,
        }
    )


def finish(records, item, day=None):
    """Finish it the way Home does: one day of a repeating to-do, or a one-off for good."""
    path = f"/api/actions/{item.id}/completion" + (f"/{day}" if day else "")
    saved = records.client.put(path)
    assert saved.status_code == 200, saved.text


def day_and_when(records, **wanted):
    """What Wave says about a day, and about when this to-do is."""
    day, _, _ = asked(records, "What’s on?", READ, show(**wanted))
    when, _, _ = asked(records, "When do I do that?", READ, on("To-do", show(about="when")))
    return day, when["message"]


@pytest.mark.parametrize(
    ("schedule", "days_until_next"),
    [
        (EVERY_DAY, 1),
        # Saved before days could be chosen, so only the cadence is there.
        ({"repeat": "daily"}, 1),
        ({"repeat": "weekly"}, 7),
        ({"every_days": 2}, 2),
    ],
    ids=["chosen days", "older daily", "older weekly", "every other day"],
)
def test_finishing_today_closes_only_today(records, schedule, days_until_next):
    [item] = records.plan(chore(**schedule))
    before, when = day_and_when(records)
    assert before["message"].startswith(f"You have one thing for today: “{PLANTS}” at 8:30 AM.")
    assert buttons(before) == [("Open to-do", "todo")]
    assert when.startswith(f"“{PLANTS}” is set for today at 8:30 AM. It repeats ")

    finish(records, item, TODAY)
    today, when = day_and_when(records)
    assert today["message"] == (f"Nothing else is set for today. You’ve already logged “{PLANTS}”.")
    assert buttons(today) == []
    following = TODAY + timedelta(days=days_until_next)
    text = "tomorrow" if days_until_next == 1 else day_name(following)
    assert when == f"You’ve already logged “{PLANTS}” today. Next is {text} at 8:30 AM."

    there, _ = day_and_when(records, todo_date=following)
    assert there["message"] == f"You have one thing for {text}: “{PLANTS}” at 8:30 AM."
    if days_until_next > 1:
        tomorrow, _ = day_and_when(records, day_offset=1)
        assert tomorrow["message"] == "Nothing in your plan is set for tomorrow."


def test_a_repeating_to_do_without_a_time_keeps_its_next_day(records):
    [item] = records.plan(chore(time=None, **EVERY_DAY))
    finish(records, item, TODAY)
    tomorrow, when = day_and_when(records, day_offset=1)
    assert tomorrow["message"] == f"You have one thing for tomorrow: “{PLANTS}”."
    assert when == f"You’ve already logged “{PLANTS}” today. Next is tomorrow."


def test_the_last_day_of_a_repeating_to_do_has_no_next(records):
    [item] = records.plan(chore(end_date=TODAY, **EVERY_DAY))
    finish(records, item, TODAY)
    tomorrow, when = day_and_when(records, day_offset=1)
    assert tomorrow["message"] == "Nothing in your plan is set for tomorrow."
    assert when == f"You’ve already logged “{PLANTS}” today."


def test_a_day_that_was_finished_was_still_planned(records):
    records.plan(chore(completions=[TODAY - timedelta(days=1), TODAY], **EVERY_DAY))
    yesterday, _ = day_and_when(records, day_offset=-1)
    assert yesterday["message"] == f"You had one thing for yesterday: “{PLANTS}” at 8:30 AM."


def test_an_occurrence_finished_early_is_not_the_next_one(records):
    """An alert the evening before lets someone finish tomorrow's already."""
    early = TODAY + timedelta(days=1)
    [item] = records.plan(chore(completions=[early], **EVERY_DAY))
    today, _ = day_and_when(records)
    assert today["message"].startswith(f"You have one thing for today: “{PLANTS}”")
    tomorrow, _ = day_and_when(records, day_offset=1)
    assert tomorrow["message"] == "Nothing in your plan is set for tomorrow."

    finish(records, item, TODAY)
    reply, calls, _ = asked(records, "When next?", READ, on("To-do", show(about="when")))
    after = TODAY + timedelta(days=2)
    assert reply["message"].endswith(f"Next is {day_name(after)} at 8:30 AM.")
    # The planner is told the same day.
    [facts] = calls[1]["observations"]["actions"]
    assert facts["next_date"] == after.isoformat()


def test_part_of_today_leaves_it_open_as_on_home(records):
    [item] = records.plan(chore(**EVERY_DAY))
    saved = records.client.put(
        f"/api/actions/{item.id}/outcome",
        json={
            "outcome": "partly_completed",
            "relevant_date": TODAY.isoformat(),
            "occurrence_date": TODAY.isoformat(),
            "time_zone": ZONE,
            "expected_revision": item.revision,
        },
    )
    assert saved.status_code == 200, saved.text
    today, when = day_and_when(records)
    assert today["message"].startswith(f"You have one thing for today: “{PLANTS}”")
    assert when.startswith(f"“{PLANTS}” is set for today")


@pytest.mark.parametrize("time", [None, "08:30"], ids=["date only", "exact time"])
def test_a_one_off_to_do_is_done_for_good(records, time):
    tomorrow = TODAY + timedelta(days=1)
    [item] = records.plan(chore(tomorrow, time=time))
    there, when = day_and_when(records, day_offset=1)
    at = " at 8:30 AM" if time else ""
    assert there["message"] == f"You have one thing for tomorrow: “{PLANTS}”{at}."
    is_on = "is set for tomorrow" if time else "is due by tomorrow"
    assert when == f"“{PLANTS}” {is_on}{at}."

    finish(records, item)
    there, when = day_and_when(records, day_offset=1)
    assert there["message"] == "Nothing in your plan is set for tomorrow."
    assert when == f"“{PLANTS}” is done."


def test_days_finished_while_it_repeated_do_not_close_a_one_off(records):
    records.plan(chore(TODAY, completions=[TODAY]))
    today, when = day_and_when(records)
    assert today["message"].startswith(f"You have one thing for today: “{PLANTS}”")
    assert when == f"“{PLANTS}” is set for today at 8:30 AM."


# --- The two questions both live models got wrong -------------------------------------------------

FOCUS = "What should I focus on today, based on my therapy session?"
REMIND = "Can you remind me what I agreed to work on today, and when?"
TONIGHT = "You have two things for today: your mood check-in at 9:00 PM and your breathing practice"
NO_OPINION = {"reply_kind": "no_opinion"}


@pytest.mark.parametrize("intent", ["question", "request"])
@pytest.mark.parametrize("message", [FOCUS, REMIND])
@pytest.mark.parametrize(
    ("choice", "more"),
    [
        ("open_wave_brief", {}),  # Luna in the live comparison
        ("reply_wave", NO_OPINION),  # Sol in the live comparison
        ("read_wave_memory", {}),
        ("read_wave_actions", {}),
    ],
)
def test_a_question_about_today_is_answered_by_the_plan(records, message, intent, choice, more):
    """The planner said what it is about. The operation that came with it cannot undo that."""
    evening_plan(records)
    decision = answer(choice, intent=intent, plan_question="day", **more)
    reply, calls, _ = asked(records, message, decision)
    assert reply["message"].startswith(TONIGHT)
    assert reply["destination"] is None and reply["draft"] is None
    assert buttons(reply) == [("Check in now", "mood"), ("Practice now", "practice")]
    # Nothing is left to choose, so there is no second request.
    assert len(calls) == 1


def test_what_the_app_looked_up_does_not_hide_the_plan(records):
    """“Work” finds the email to a manager. The planner has to see tonight’s plan beside it."""
    items = fictional_actions()
    plan = [
        planned(items["mood"], time="21:00", days=WEEKDAYS),
        planned(items["practice"], time="21:30", days=WEEKDAYS),
        planned(items["todo"], TODAY + timedelta(days=3), "10:30", title="Email your manager"),
    ]
    # As on the demo's first day, all of it was agreed today.
    records.plan(*(item.model_copy(update={"created_at": datetime.now(UTC)}) for item in plan))
    reply, calls, _ = asked(records, REMIND, show())
    observed = calls[0]["observations"]
    assert [item["text"][:18] for item in observed["memory"]["found"]] == ["Email your manager"]
    assert len(observed["actions"]) == 3 and "show_wave_actions" in calls[0]["allowed"]
    assert reply["message"].startswith(TONIGHT)
    assert "“Email your manager” on" in reply["message"]


def test_an_older_agreement_still_comes_from_the_records(records):
    items = fictional_actions()
    records.plan(planned(items["todo"], TODAY + timedelta(days=3), title="Email your manager"))
    pick = answer("show_wave_memory", intent="question", matches=[0])
    reply, _, _ = asked(records, "What did I agree to do about my manager?", pick)
    assert "In your plan now\n• Email your manager" in reply["message"]


def test_what_happened_yesterday_is_not_answered_from_the_plan(records):
    evening_plan(records)
    look = answer("read_wave_memory", intent="question", plan_question="day", day_offset=-1)
    none = answer("show_wave_memory", intent="question")
    reply, _, _ = asked(records, "How did yesterday go?", look, none)
    assert not reply["message"].startswith("You had")


@pytest.mark.parametrize("field", ["notes", "feelings_after", "how_it_went"])
def test_what_they_said_about_a_practice_is_kept_wherever_the_planner_puts_it(records, field):
    """Both live models heard this. Only one of them put it in the field a practice has."""
    evening_plan(records)
    felt = "I felt a bit calmer afterward."
    report = answer(
        "complete_wave_action",
        intent="report",
        outcome="completed",
        day_offset=0,
        report={"actual_minutes": 4, field: felt},
    )
    said = f"I did the breathing practice for four minutes. {felt}"
    reply, _, _ = asked(records, said, READ, on("practice", report))
    lines = {line["label"]: line["value"] for line in reply["draft"]["lines"]}
    assert lines == {"Outcome": "Completed", "Time": "4 min", "Note": felt}
    assert not reply["changed"]


def test_words_they_never_said_do_not_become_a_note(records):
    evening_plan(records)
    report = answer(
        "complete_wave_action",
        intent="report",
        outcome="completed",
        day_offset=0,
        report={"feelings_after": "Deeply relaxed"},
    )
    reply, _, _ = asked(records, "I did my breathing.", READ, on("practice", report))
    assert "Note" not in {line["label"] for line in reply["draft"]["lines"]}


# --- Why ------------------------------------------------------------------------------------------

REASON = "Writing it down helps you remember the days that went fine."


def with_session(records, text=REASON):
    recording_id, _ = records.session(days=6, text=text)
    items = fictional_actions()
    [mood] = records.plan(
        planned(items["mood"], time="21:00", days=WEEKDAYS).model_copy(
            update={"recording_id": UUID(recording_id)}
        )
    )
    return mood


def test_why_is_answered_with_a_line_they_reviewed(records):
    with_session(records)

    def choose(facts):
        observed = facts["observations"]
        if "actions" not in observed:
            return READ
        if "memory" not in observed:
            return show(about="why")
        texts = [item["text"] for item in observed["memory"]["found"]]
        return answer("show_wave_memory", intent="question", matches=[texts.index(REASON)])

    calls = records.use(choose)
    reply = Chat(records.client).say("Why am I rating my days at all?")
    assert reply["message"] == (
        f"From your session summary of {day_name(TODAY - timedelta(days=6))}:\n• {REASON}"
    )
    assert reply["destination"] is None and len(calls) == 3
    # Saved text is in view now, so nothing else can be done in this turn.
    assert calls[-1]["allowed"] == ["reply_wave", "show_wave_memory"]


def test_a_reason_is_never_made_up(records):
    with_session(records, text="You talked about the weather.")
    none = answer("show_wave_memory", intent="question", matches=[])
    reply, _, _ = asked(records, "Why the mood thing?", READ, show(about="why"), none)
    assert reply["message"] == (
        "Your session summary doesn’t say why for your mood check-in. "
        "You could ask about it in your next session."
    )


def test_a_reason_is_not_kept_in_the_chat(records):
    """It is read from the summary each time, so an edit or a deletion there always counts."""
    with_session(records)
    pick = answer("show_wave_memory", intent="question", matches=[0])
    reply, _, chat = asked(records, "Why the mood thing?", READ, show(about="why"), pick)
    assert REASON in reply["message"]
    run = records.services.agent_runner._read(chat.path.rsplit("/", 1)[1])
    stored = json.dumps(run.model_dump(mode="json"), ensure_ascii=False)
    assert REASON not in stored and RECALLED in stored


def test_asking_why_without_a_session_summary_says_what_is_missing(records):
    evening_plan(records)
    reply, calls, _ = asked(records, "Why breathing?", READ, on("practice", show(about="why")))
    assert reply["message"] == (
        "I can’t see a reviewed session summary for your breathing practice, "
        "so I can’t tell you why it was agreed."
    )
    assert len(calls) == 2
