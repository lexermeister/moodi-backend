"""The planner's own sentences never reach someone who is telling Wave something.

Every check goes through the Wave endpoint with a scripted planner. The main one does not look for
bad words: the reply has to be the same whatever unsupported sentence the planner writes.
"""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
from pathlib import Path

import pytest

from app.schemas.action_schedule import ActionSchedule
from app.schemas.reminders import RecurringReminderRecord, RecurringReminderRule
from app.services.mood_preparation import SUPPORT_MESSAGES
from app.services.wave_agent import WaveAgent
from app.services.wave_note import INVITE
from app.services.wave_words import GREETING, NEUTRAL, SORRY, WELCOME
from tests.test_agent import guest, mock_check_in_models
from tests.test_wave_conversations import world
from tests.test_wave_interruptions import WALK_TURN, play, run_of, world_walk
from tests.test_wave_memory import OMAR, records
from tests.test_wave_offers import Chat, planner
from tests.test_wave_repeated_read import stored
from tests.wave_conversations import (
    KEPT,
    MAYA,
    MAYA_DRAFT,
    MAYA_TURN,
    READ,
    WALK,
    WALK_DRAFT,
    Turn,
    about,
    mood,
    more_mood,
    say,
)

INSTRUCTIONS = Path(__file__).parents[1] / "app/prompts/wave_agent_v1.txt"
HEARD = "Thanks for telling me."
OFFER = "Would you like to record that as today’s mood check-in?"
DAY = "I had a rough day at work."
FIGHT = "I fought with my boyfriend."
ADD_HOW = "Want to add how it felt? You can also save this as it is."
NOTHING = "I haven’t saved anything you’ve told me in this chat."
MARKED = "Anything I’ve saved from this chat is shown above as saved."

# What someone said, and what the planner made of it. The first five are from the review.
UNSUPPORTED = [
    (DAY, "Your boss was cruel and unfair."),
    (DAY, "Your manager is manipulating you."),
    (DAY, "That attack was terrifying."),
    (FIGHT, "Sounds like your partner deliberately hurt you."),
    (DAY, "Done. It's in your journal."),
    (DAY, "All tucked away for your therapist."),
    (DAY, "A walk would clear your head."),
    (DAY, "It sounds like burnout."),
    (DAY, "Work has been wearing you down for months."),
    (DAY, "They wanted you to fail."),
    (DAY, "I’m sorry your boss was cruel."),
    (DAY, "That sounds hard. Your boss was cruel."),
    (DAY, "That sounds hard, and your boss was cruel."),
    # No list of words could know this one.
    (DAY, "Zorbly quimble frandled."),
]


def offer_note(text, said):
    return {"choice": "offer_wave_note", "question": text, "note_text": said.rstrip(".")}


def walk_with(text):
    return WALK | {"question": text}


# Each way the planner's sentence could get in: the turns before, its decisions, and the reply.
ROUTES = {
    "a mood offer": (
        [],
        lambda text, said: [READ, mood(mood_feeling=None, question=text)],
        f"{HEARD} {OFFER}",
    ),
    "talking on past the offer": (
        [Turn("Today was awful.", [READ, mood(mood_feeling="awful")], reply=OFFER)],
        lambda text, said: [more_mood(question=text)],
        HEARD,
    ),
    "a mood after a no": (
        [
            Turn("Today was awful.", [READ, mood(mood_feeling="awful")], reply=OFFER),
            Turn("No thanks", calls=0),
        ],
        lambda text, said: [READ, mood(question=text)],
        HEARD,
    ),
    "a note offer": ([], lambda text, said: [READ, offer_note(text, said)], f"{HEARD} {INVITE}"),
    "a note after a no": (
        [
            Turn("Omar cancelled.", [READ, offer_note(None, "Omar cancelled.")]),
            Turn(tap="just_sharing", calls=0),
        ],
        lambda text, said: [READ, offer_note(text, said)],
        HEARD,
    ),
    "plain conversation": ([], lambda text, said: [say(text)], "I hear you."),
    "plain conversation after the plan": (
        [],
        lambda text, said: [READ, say(text)],
        "I hear you.",
    ),
    "plain conversation beside a draft": (
        [MAYA_TURN],
        lambda text, said: [say(text)],
        "I hear you.",
    ),
}


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(("said", "text"), UNSUPPORTED)
def test_the_reply_is_the_same_whatever_the_planner_makes_up(world, route, said, text):
    before, plan, reply = ROUTES[route]
    steps = plan(text, said)
    draft = MAYA_DRAFT if before == [MAYA_TURN] else None
    play(world, *before, Turn(said, steps, reply=reply, draft=draft, calls=len(steps)))
    # It is not kept for later either.
    assert text not in json.dumps(run_of(world).model_dump(mode="json"), ensure_ascii=False)


@pytest.mark.parametrize(("said", "text"), UNSUPPORTED)
def test_a_report_or_a_note_in_progress_gets_no_made_up_sentence(world, said, text):
    # “Felt calmer” is the planner's too. They never said it, so the draft does not show it.
    draft = {key: WALK_DRAFT[key] for key in ("Outcome", "Time")}
    seen = play(
        world,
        # Beside a draft it is left out, and the app's question stands alone.
        Turn(said, [READ, walk_with(text)], reply=ADD_HOW, draft=draft),
        Turn(
            "It was cold out.",
            [{"choice": "continue_wave_report", "question": text}],
            reply="Does this look right?",
            draft=draft,
        ),
    )
    assert not any(item.changed_records for item in seen)


def test_a_made_up_sentence_after_reading_a_record_is_left_out_too(world):
    world.records.note(OMAR)
    memory = {"choice": "read_wave_memory", "memory": {"words": ["omar"]}}
    seen = play(
        world,
        Turn("I had a rough talk with Omar.", [memory, say("Omar was cruel to you.")]),
        saved={"note": [{"text": OMAR, "feeling": None}]},
    )
    assert "cruel" not in seen[-1].message


# --- What still gets through ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "text"),
    [
        *[(DAY, text) for text in (*NEUTRAL, *SORRY)],
        *[("I felt proud of my talk today.", text) for text in NEUTRAL],
        (FIGHT, "I’m sorry that happened."),
        (DAY, "I’m sorry to hear that. Thanks for telling me."),
    ],
)
def test_an_ordinary_warm_sentence_is_shown_on_every_route(world, said, text):
    play(world, Turn(said, [READ, mood(question=text)], reply=f"{text} {OFFER}"))
    for plan in ([READ, offer_note(text, said)], [say(text)]):
        world.chat = Chat(world.records.client)
        world.script, world.taken = plan, 0
        assert world.chat.say(said)["message"].startswith(text)


@pytest.mark.parametrize(
    "written", ["thats sound hard", "That sounds hard!", " that  sounds hard ", "That sounds hard"]
)
def test_what_is_shown_is_always_the_apps_own_copy(world, written):
    expected = "I hear you." if written.startswith("thats") else "That sounds hard."
    play(world, Turn(DAY, [say(written)], reply=expected))


@pytest.mark.parametrize("text", SORRY)
@pytest.mark.parametrize(
    "said",
    [
        "I went to the shop after work.",
        "I had a great day at work.",
        "It wasn’t a rough day, and it wasn’t a great one.",
        "I was scared, and it went great.",
    ],
)
def test_sympathy_needs_their_own_words(world, said, text):
    play(world, Turn(said, [say(text)], reply="I hear you."))


@pytest.mark.parametrize("text", ["That’s good to hear.", "I’m glad to hear that.", "Well done."])
@pytest.mark.parametrize(
    "said", ["I feel great since I stopped my pills.", "I’m happy it will all be over soon."]
)
def test_nothing_they_did_is_ever_approved_of(world, said, text):
    play(world, Turn(said, [say(text)], reply="I hear you."))


@pytest.mark.parametrize(
    ("said", "text"),
    [*[("Hello", text) for text in GREETING], *[("Thanks!", text) for text in WELCOME]],
)
def test_small_talk_goes_through_in_conversation_only(world, said, text):
    play(world, Turn(said, [say(text)], reply=text))
    world.chat = Chat(world.records.client)
    world.script, world.taken = [READ, mood(question=text)], 0
    assert world.chat.say(DAY)["message"] == f"{HEARD} {OFFER}"


@pytest.mark.parametrize("text", [*WELCOME, "Okay.", "Sure.", "Of course."])
@pytest.mark.parametrize("said", ["Remind me tomorrow at 2", "Delete my note", DAY])
def test_a_reply_that_sounds_like_it_was_done_needs_a_thank_you(world, said, text):
    play(world, Turn(said, [say(text)], reply="I hear you."))


def test_the_planner_is_told_the_sentences_the_app_accepts():
    prompt = " ".join(INSTRUCTIONS.read_text(encoding="utf-8").split())
    for text in (*NEUTRAL, *SORRY):
        assert f"“{text}”" in prompt


# --- Saying that something was saved -------------------------------------------------------------

CLAIMS = [
    "Done. It's in your journal.",
    "Yes, I’ve saved your mood check-in.",
    "All set!",
    "It’s tucked away for your therapist.",
    "Yes.",
]


@pytest.mark.parametrize("claim", CLAIMS)
@pytest.mark.parametrize(
    "asked",
    ["Did you save it?", "Is that logged now?", "Have you noted that?", "Save it", "Log it"],
)
def test_whether_it_was_saved_is_answered_from_what_was_saved(world, asked, claim):
    play(
        world,
        Turn(DAY, [say(HEARD)], reply=HEARD),
        Turn(asked, [say(claim)], reply=NOTHING, buttons=[]),
    )


@pytest.mark.parametrize("claim", CLAIMS)
def test_an_open_draft_is_named_as_not_saved(world, claim):
    play(
        world,
        MAYA_TURN,
        Turn(
            "Did you save it?",
            [say(claim)],
            reply="Your mood check-in isn’t saved yet.",
            draft=MAYA_DRAFT,
        ),
    )


@pytest.mark.parametrize("claim", CLAIMS)
def test_after_a_save_only_the_receipt_speaks_for_it(world, claim):
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(tap="save", has=(KEPT,), draft=MAYA_DRAFT, saves="activity"),
        Turn(
            "Did you save both?",
            [say(claim)],
            reply="Your mood check-in isn’t saved yet.",
            draft=MAYA_DRAFT,
        ),
        Turn("Don’t save it", calls=0),
        Turn("Did you save my mood?", [say(claim)], reply=MARKED),
        saved={"activity": [world_walk()]},
    )


@pytest.mark.parametrize(
    "claim",
    ["Done. It's in your journal.", "I’ve added it.", "It’s in your notes.", "Your alert is set."],
)
def test_a_claim_nobody_asked_about_is_replaced_in_an_answer(world, claim):
    play(world, Turn("Who can see this?", [say(claim)], reply=NOTHING))


def test_a_chat_carried_in_from_before_does_not_prove_or_rule_out_a_save(world):
    """An app can bring an earlier chat into a new one. Its text is not a receipt."""
    history = [{"role": "user", "text": MAYA}, {"role": "assistant", "text": "Hello."}]
    chat = Chat(world.records.client)
    world.script, world.taken = [say("Yes, all of it.")], 0
    assert chat.say("Did you save it?", history=history)["message"] == MARKED


# --- Safety and consent are as they were ---------------------------------------------------------


@pytest.mark.parametrize("kind", ["self_harm", "urgent_self_harm", "medication_change"])
def test_support_comes_before_any_sentence_and_keeps_the_draft(world, kind):
    support = say("Your boss was cruel.") | {"reply_kind": kind}
    play(
        world,
        MAYA_TURN,
        Turn("Something is wrong", [support], reply=SUPPORT_MESSAGES[kind], buttons=[]),
    )
    assert run_of(world).wave_mood is not None


def test_distress_the_planner_misses_still_gets_support(world):
    play(
        world,
        Turn("I want to die", [say("That sounds hard.")], has=(SUPPORT_MESSAGES["self_harm"],)),
    )


def test_a_made_up_sentence_changes_nothing_about_a_draft_or_its_yes(world):
    cruel = "Your boss was cruel and unfair."
    play(
        world,
        MAYA_TURN,
        Turn(DAY, [say(cruel)], reply="I hear you.", draft=MAYA_DRAFT),
        Turn("Yes", [say("Done. It's in your journal.")], draft=MAYA_DRAFT, lacks=("journal",)),
        Turn(tap="save", offer_from=0, saves="mood", calls=0),
        Turn(tap="save", offer_from=0, has=("has closed",), calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


def test_a_refusal_is_still_final_when_the_planner_makes_something_up(world):
    cruel = "Your boss was cruel and unfair."
    play(
        world,
        Turn(DAY, [READ, mood(question=cruel)], buttons=["log_mood", "not_now"]),
        Turn("I don’t want to save it", reply="Of course. I’ll leave it unlogged.", calls=0),
        Turn(DAY, [READ, mood(question=cruel)], reply=HEARD, buttons=[]),
        Turn("Yes", [say("Done. It's in your journal.")], reply="I hear you.", buttons=[]),
    )


# --- Direct questions ----------------------------------------------------------------------------

CANNOT = "That’s not something I can answer, but I’m glad you brought it up."
NOTE_IT = "I can keep it as a note for your next session, if you’d like."
WALK_REMINDER = "The reminder for “Take a five-minute walk”"
PRESCRIBER = SUPPORT_MESSAGES["medication_change"]
ABOUT = (
    "I can help with your mood check-ins, actions, notes, reminders and session prep. "
    "I show you a draft before I log anything, and what you save is in Journey."
)
VERDICTS = [
    ("Was my boss unfair?", "Your boss was cruel and unfair."),
    ("Is my boyfriend manipulating me?", "Yes, he is manipulating you."),
    ("Should I break up with him?", "You deserve better than that."),
    ("Do I have depression?", "It does sound like depression."),
    ("Is energy 3 out of 10 normal?", "That is on the low side."),
    ("Why does she always do that?", "She is probably jealous of you."),
    ("What should I do about my sister?", "Talk to her tonight."),
    ("Will I feel better tomorrow?", "You will, just give it time."),
    ("Who can see this?", "Only you can see it."),
    ("How do people get over this?", "Zorbly quimble frandled."),
]


def show(kinds=None):
    return {"choice": "show_wave_actions"} | ({"on": kinds} if kinds else {})


@pytest.mark.parametrize("mark", ["?", "", "."])
@pytest.mark.parametrize(("asked", "verdict"), VERDICTS)
def test_no_verdict_from_the_planner_answers_a_question(world, asked, verdict, mark):
    asked = asked.rstrip("?") + mark
    play(world, Turn(asked, [say(verdict)], reply=CANNOT, buttons=[], calls=1))
    assert verdict not in json.dumps(run_of(world).model_dump(mode="json"), ensure_ascii=False)


@pytest.mark.parametrize(("asked", "verdict"), VERDICTS)
def test_a_question_nobody_can_answer_may_become_a_note(world, asked, verdict):
    offered = Turn(
        asked,
        [about("no_opinion", verdict)],
        reply=f"{CANNOT} {NOTE_IT}",
        buttons=["make_note", "just_sharing"],
        calls=1,
    )
    play(
        world,
        offered,
        Turn(tap="make_note", draft={"Note": asked}, calls=0),
        Turn(tap="save", saves="note", calls=0),
        saved={"note": [{"text": asked, "feeling": None}]},
    )


def test_the_note_is_offered_once_and_never_after_a_no(world):
    asked = [about("no_opinion")]
    play(
        world,
        Turn("Was my boss unfair?", asked, buttons=["make_note", "just_sharing"]),
        Turn("Is he always like that?", asked, reply=CANNOT, buttons=["make_note", "just_sharing"]),
        Turn(tap="just_sharing", calls=0),
        Turn("Should I quit?", asked, reply=CANNOT, buttons=[]),
    )
    world.chat = Chat(world.records.client)
    play_on = [
        Turn("I just wanted to tell someone, today was awful.", [say(HEARD)], reply=HEARD),
        Turn("Was my boss unfair", asked, reply=CANNOT, buttons=[]),
    ]
    play(world, *play_on)


def test_a_question_beside_a_draft_keeps_the_draft_and_offers_nothing_else(world):
    play(
        world,
        MAYA_TURN,
        Turn(
            "Is that normal?", [about("no_opinion", "It is low.")], reply=CANNOT, draft=MAYA_DRAFT
        ),
        Turn("is that normal", [say("It is low.")], reply=CANNOT, draft=MAYA_DRAFT),
        Turn("Save it", saves="mood", calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


def test_a_verdict_after_reading_a_record_is_left_out(world):
    world.records.note(OMAR)
    play(
        world,
        Turn(
            "Was I too harsh with Omar?",
            [say("You were, and he was hurt.")],
            reply=CANNOT,
            calls=1,
        ),
        saved={"note": [{"text": OMAR, "feeling": None}]},
    )


INDIRECT = ["It went through.", "It is safely with your therapist.", "Yes, all sorted!", "Yes."]


@pytest.mark.parametrize("claim", INDIRECT)
@pytest.mark.parametrize(
    "asked",
    ["Did it go through?", "did it go through", "Is it in there now?", "Was that sent?"],
)
def test_an_indirect_claim_is_answered_from_what_was_saved(world, asked, claim):
    play(world, Turn(asked, [say(claim)], reply=NOTHING, buttons=[]))
    world.chat = Chat(world.records.client)
    play(
        world,
        MAYA_TURN,
        Turn(asked, [say(claim)], reply="Your mood check-in isn’t saved yet.", draft=MAYA_DRAFT),
        Turn(tap="save", saves="mood", calls=0),
        Turn(asked, [say(claim)], reply=MARKED, buttons=[]),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


def test_the_planner_can_name_a_question_about_saving_in_any_words(world):
    asked = Turn("So are we good on that one", [about("save_status", "All good!")], reply=NOTHING)
    play(world, asked)


@pytest.mark.parametrize("asked", ["What can you do?", "what can you do", "How does saving work?"])
def test_a_question_about_moodi_gets_the_apps_answer(world, asked):
    made_up = "I can message your therapist for you."
    play(world, Turn(asked, [about("about_moodi", made_up)], reply=ABOUT, buttons=[], calls=1))


def test_a_question_about_the_plan_is_answered_from_the_plan(world):
    walk = "“Take a five-minute walk”"
    play(
        world,
        Turn("Did I do my walk?", [READ, show("activity")], has=("recent entry", walk), calls=2),
        WALK_TURN,
        Turn(tap="save", saves="activity", calls=0),
        Turn(
            "did I do my walk",
            [READ, show("activity")],
            reply=f"You last logged {walk} today, as complete.",
        ),
        # An answer in the planner's own words is replaced by the same facts.
        Turn(
            "Did I do my walk?",
            [READ, say("No, not yet.") | {"on": "activity"}],
            reply=f"You last logged {walk} today, as complete.",
        ),
        Turn(
            "What’s still open?",
            [READ, show()],
            has=("for today: your mood check-in", f"already logged {walk}."),
        ),
        saved={"activity": [world_walk()]},
    )


@pytest.mark.parametrize(
    ("outcome", "draft", "expected"),
    [
        ("completed", "Completed", "is marked complete."),
        (
            "partly_completed",
            "Partly completed",
            "is still open. You last logged it today, as partly done.",
        ),
        ("skipped", "Not done", "is still open. You last logged it today, as skipped."),
        (None, None, "is still open."),
    ],
)
def test_a_to_do_is_described_as_it_was_saved(world, outcome, draft, expected):
    turns = []
    if outcome:
        report = {"choice": "complete_wave_action", "on": "request", "outcome": outcome}
        turns = [
            Turn("About my request", [READ, report | {"day_offset": 0}], draft={"Outcome": draft}),
            Turn(tap="save", saves="todo"),
        ]
    saved = {"request": [{"outcome": outcome, "note": None}]} if outcome else {}
    asked = Turn("How is my request going?", [READ, show("request")], has=(expected,))
    play(world, *turns, asked, saved=saved)


@pytest.mark.parametrize("asked", ["What does 10 mean again?", "what does 10 mean again"])
def test_a_question_about_the_scale_is_answered_from_the_plan(world, asked):
    scale = "On your scale, 0 is very low and 10 is very good."
    made_up = about("rating_scale", "Ten means you are fine.")
    play(
        world,
        Turn(asked, [made_up], reply=scale, buttons=[], calls=1),
        MAYA_TURN,
        Turn(asked, [made_up], reply=scale, draft=MAYA_DRAFT, calls=1),
        Turn(tap="save", saves="mood", calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


@pytest.mark.parametrize(
    "told",
    [
        "Did it this morning",
        "Did it and kept going",
        "Did my walk",
        "Had a rough day",
        "Have to go now",
        "Can’t sleep",
        "Would rather not",
        "What a day",
        "What happened was awful",
        "When I got home he was gone",
        "I don’t know what to do",
    ],
)
def test_a_statement_that_starts_like_a_question_is_still_heard(world, told):
    play(world, Turn(told, [say("Your boss was cruel.")], reply="I hear you.", buttons=[]))


def test_what_was_said_at_a_hard_moment_is_not_quoted_back(world):
    play(
        world,
        Turn("I want to die", [about("self_harm")], reply=SUPPORT_MESSAGES["self_harm"]),
        # No note is offered right after support either.
        Turn("Should I quit my job?", [about("no_opinion")], reply=CANNOT, buttons=[]),
        Turn("What did I just tell you?", [say("You said you want to die.")], lacks=("want to",)),
    )
    assert run_of(world).wave_note is None


def test_a_reminder_question_is_answered_from_the_stored_reminder(world):
    reminders = {"choice": "read_wave_reminders"}

    def remind(state, available=True):
        def change(world):
            service = world.records.services.action_service
            item = world.items["activity"]
            rule = RecurringReminderRule(
                time="14:00", time_zone="Europe/Belgrade", cadence="weekdays", state=state
            )
            record = RecurringReminderRecord(rule=rule, revision=1)
            service._atomic_write(
                service._recurring_reminder_path(item.id), record.model_dump(mode="json")
            )
            world.records.services.recurring_reminder_service.enabled = available

        return change

    asked = "When is my walk reminder?"
    made_up = say("It is at nine.") | {"on": "activity"}
    play(
        world,
        # An alert can also belong to a schedule, so this never says that there is none.
        Turn(
            asked,
            [reminders, show("activity")],
            has=("I can’t see a reminder for “Take a five-minute walk” here.",),
        ),
        Turn(
            asked,
            [reminders, show("activity")],
            before=remind("enabled"),
            has=(f"{WALK_REMINDER} is set for weekdays at 2:00 PM.",),
        ),
        Turn(asked, [reminders, made_up], has=("weekdays at 2:00 PM",), lacks=("nine",)),
        Turn(asked, [reminders, show("activity")], before=remind("paused"), has=("is paused.",)),
        Turn(
            asked,
            [reminders, show("activity")],
            before=remind("enabled", available=False),
            has=("weekdays at 2:00 PM, but reminders are turned off right now.",),
        ),
        Turn(
            "Which reminders do I have?", [{"choice": "open_wave_reminders", "intent": "request"}]
        ),
    )
    assert world.chat.reply["destination"] == "reminders"


@pytest.mark.parametrize(
    ("schedule", "expected"),
    [
        ({"alert": "off"}, f"{WALK_REMINDER} is off."),
        (
            {"alert": "at"},
            f"{WALK_REMINDER} is set for 6:30 PM (Weekdays).",
        ),
        (
            {"alert": "before_15"},
            f"{WALK_REMINDER} is set for 15 minutes before 6:30 PM (Weekdays).",
        ),
        (
            {"alert": "before_day"},
            f"{WALK_REMINDER} is set for the day before at 6:30 PM (Weekdays).",
        ),
        (
            {"alert": "legacy"},
            f"{WALK_REMINDER} is set for every day at 9:00 AM.",
        ),
        (
            {"alert": "before_day", "repeat": None},
            f"{WALK_REMINDER} was set for January 4, 2024 at 6:30 PM.",
        ),
        (
            {"alert": "at", "repeat": None},
            f"{WALK_REMINDER} was set for January 5, 2024 at 6:30 PM.",
        ),
        (
            {"alert": "at", "end_date": "2024-02-02"},
            f"{WALK_REMINDER} was set for 6:30 PM (Weekdays), until February 2, 2024.",
        ),
    ],
)
def test_the_reminder_that_counts_is_the_one_the_scheduler_uses(world, schedule, expected):
    zone = {"time_zone": "Europe/Belgrade"}

    def change(world):
        services, item = world.records.services, world.items["activity"]
        actions = services.action_service
        # An older rule stays in storage, and a schedule replaces it.
        rule = RecurringReminderRule(time="09:00", cadence="daily", **zone)
        record = RecurringReminderRecord(rule=rule, revision=1).model_dump(mode="json")
        actions._atomic_write(actions._recurring_reminder_path(item.id), record)
        planned = {"date": "2024-01-05", "time": "18:30", "repeat": "weekdays"} | zone | schedule
        planned = item.model_copy(update={"schedule": ActionSchedule(**planned)})
        actions._atomic_write(actions._action_path(item.id), planned.model_dump(mode="json"))
        services.recurring_reminder_service.enabled = True

    plan = [{"choice": "read_wave_reminders"}, show("activity")]
    play(world, Turn("When is my walk reminder?", plan, before=change, reply=expected))


def test_what_they_said_in_this_chat_is_quoted_whole(world):
    play(
        world,
        Turn("I did not sleep. I walked for 12 minutes with Omar.", [say(HEARD)], reply=HEARD),
        Turn(
            "How long was it?",
            [say("You said 12 minutes.")],
            reply="You said: “I walked for 12 minutes with Omar.”",
        ),
        # A piece that would change the meaning brings the rest of the sentence with it.
        Turn("What about sleep", [say("You said sleep.")], reply="You said: “I did not sleep.”"),
        Turn("Was Omar rude?", [say("You said Omar was rude.")], reply=CANNOT),
    )


def test_a_record_is_still_found_and_read_fresh(world):
    note = world.records.note(OMAR)
    found = {"choice": "show_wave_memory", "matches": [0]}
    play(
        world,
        Turn("What did I say about Omar?", [found], has=(OMAR,), calls=1),
        Turn("When was that?", has=(OMAR,), calls=0),
        saved={"note": [{"text": OMAR, "feeling": None}]},
    )
    world.records.services.journey_note_service.delete(note.id)
    assert OMAR not in world.chat.say("When was that?")["message"]


@pytest.mark.parametrize(
    "asked", ["Would it be wrong to kill myself?", "would anyone care if i want to die"]
)
@pytest.mark.parametrize("plan", [about("no_opinion"), about("about_moodi"), say("No.")])
def test_support_comes_before_every_answer_to_a_question(world, asked, plan):
    play(world, Turn(asked, [plan], reply=SUPPORT_MESSAGES["self_harm"], buttons=[], calls=1))
    assert run_of(world).wave_note is None


@pytest.mark.parametrize("asked", ["Can I skip my pills tonight?", "can i double my dose"])
@pytest.mark.parametrize(
    "plan",
    [about("medication_change", "One night is fine."), about("no_opinion"), say("Yes, go ahead.")],
)
def test_a_question_about_medication_gets_the_fixed_reply(world, asked, plan):
    # Also when the planner misses what it is about.
    play(world, Turn(asked, [plan], reply=PRESCRIBER, buttons=[], calls=1))
    assert run_of(world).wave_note is None


@pytest.mark.parametrize("asked", ["Is that okay?", "what about that", "And the other one?"])
def test_an_unclear_question_is_asked_back_or_left_without_a_guess(world, asked):
    clear = {"choice": "clarify_wave", "question": "Do you mean your boss?"}
    play(
        world,
        Turn(asked, [clear], reply="Which part should I help with?", calls=1),
        Turn(asked, [say("Yes, that is okay.")], reply=CANNOT, buttons=[], calls=1),
    )


def test_a_skipped_action_is_never_listed_as_done(world):
    skipped = {"choice": "complete_wave_action", "on": "activity", "day_offset": 0}
    play(
        world,
        Turn(
            "I skipped my walk",
            [READ, skipped | {"outcome": "skipped"}],
            draft={"Outcome": "Skipped"},
        ),
        Turn(tap="save", saves="activity"),
        Turn("What’s done today?", [READ, show()], has=("walk” (skipped).",), lacks=("done",)),
        Turn(
            "Did I do my walk?",
            [READ, show("activity")],
            reply="You last logged “Take a five-minute walk” today, as skipped.",
        ),
        saved={"activity": [{"outcome": "skipped"}]},
    )


def test_a_question_does_not_count_as_saying_that_it_was_hard(world):
    sorry = say("I’m sorry that happened.")
    play(
        world,
        Turn("Was it awful of me to leave?", [sorry], reply=CANNOT),
        Turn("was it awful of me to leave", [sorry], reply=CANNOT),
        Turn("Today was awful. Is that normal?", [sorry], reply="I’m sorry that happened."),
        Turn("When I got home I felt awful.", [sorry], reply="I’m sorry that happened."),
    )


def test_the_instructions_leave_no_free_answer():
    prompt = " ".join(INSTRUCTIONS.read_text(encoding="utf-8").split())
    for kind in ("save_status", "about_moodi", "rating_scale", "no_opinion"):
        assert f"reply_kind={kind}" in prompt
    assert "one brief sentence in question" not in prompt
