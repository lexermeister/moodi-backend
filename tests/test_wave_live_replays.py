"""Turns from the live run on December 26, 2026 that went wrong, with the planner's own decisions.

The messages are fictional. The first tests replay what the planner chose, word for word. The others
change the words, the order and the decisions, because the next run will not choose the same.
"""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.schemas.wave import WaveDecision
from app.services.agent_runner import StoredRun
from app.services.wave_response import CANNOT_ANSWER, NOTHING_SAVED, UNSURE_PICK
from scripts import evaluate_wave
from tests.test_agent import guest, mock_check_in_models
from tests.test_wave_conversations import world
from tests.test_wave_interruptions import FAILURE, play, run_of, world_walk
from tests.test_wave_memory import records
from tests.test_wave_offers import planner
from tests.test_wave_repeated_read import stored
from tests.wave_conversations import (
    CONFIRM,
    KEPT,
    MAYA_DRAFT,
    MAYA_TURN,
    READ,
    ROUGH,
    WALK,
    WALK_DRAFT,
    WALKED,
    Scenario,
    Turn,
    about,
    mood,
    say,
)
from tests.wave_support import SUPPORT_MESSAGES

MEETING = "I just wanted to tell someone I got through the team meeting without freezing."
PROUD = "I felt proud on the way home."
LOBBY = (
    "I tried the walk today, but I only made it to the lobby for two minutes. "
    "I felt a little calmer for getting started, but didn’t go outside."
)
LOBBY_REPORT = {
    "choice": "complete_wave_action",
    "matches": [2],
    "outcome": "partly_completed",
    "activity": "walk",
    "day_offset": 0,
    "question": "Thanks for sharing.",
    "report": {
        "actual_minutes": 2.0,
        "how_it_went": (
            "I tried the walk today, but I only made it to the lobby for two minutes. "
            "I didn’t go outside."
        ),
        "feelings_after": "I felt a little calmer for getting started.",
    },
}
THANKS = {"choice": "reply_wave", "question": "Thanks for sharing."}


@pytest.fixture
def live(tmp_path):
    """Play a chat over the API as the live run did, with these decisions in this order."""

    def play(turns, *decisions):
        left, sent = [WaveDecision.model_validate(item) for item in decisions], []

        def respond(**kwargs):
            if kwargs["text_format"] is not WaveDecision:
                raise RuntimeError("A saved report can do without its summary")
            sent.append(kwargs)
            return SimpleNamespace(output_parsed=left.pop(0))

        client = SimpleNamespace(responses=SimpleNamespace(parse=respond))
        with evaluate_wave.local_site(client, tmp_path) as site:
            plan = json.loads(evaluate_wave.PLAN.read_text())
            actions = evaluate_wave.dated_today(plan, evaluate_wave.days_before(0))
            evaluate_wave.open_workspace(site)
            evaluate_wave.load_plan(site, actions)
            chat = {"name": "live", "turns": [{"expect": {}} | turn for turn in turns]}
            seen = evaluate_wave.run_chats(site, actions, lambda *_: [], [chat])
        assert left == [] and len(sent) == len(decisions)
        assert all(request["store"] is False for request in sent)
        assert not any("previous_response_id" in request for request in sent)
        return [turn.get("seen") for turn in seen]

    return play


def play_to(world, *turns):
    """Play these turns without saying what has to follow each."""
    return world.play(Scenario("test", "", list(turns)))


def play_on(world, turn):
    """One more message in the same chat."""
    world.script, world.taken = turn.plan, 0
    reply = world.chat.say(turn.say)
    assert reply["message"] in (HEARD, SHARED) and reply["offer"] is None and not reply["waiting"]


# --- The turns as they were ----------------------------------------------------------------------


def test_someone_who_only_wants_to_share_is_answered_and_offered_nothing(live):
    first, second = live([{"say": MEETING}, {"say": PROUD}], READ, READ, READ, READ)
    assert first["message"] == "Thanks for telling me."
    # Not the same sentence twice in a row.
    assert second["message"] == "Thanks for sharing."
    for seen in (first, second):
        assert not (seen["offer"] or seen["draft"] or seen["waiting"] or seen["failed"])
        assert seen["saved"] == {}


def test_the_same_walk_after_a_no_is_a_new_draft_that_only_its_save_writes(live):
    turns = [{"say": LOBBY}, {"tap": "decline"}, {"say": LOBBY}, {"tap": "accept"}]
    told, refused, again, saved = live(turns, READ, LOBBY_REPORT, READ, THANKS)
    assert told["draft"]["lines"]["Outcome"] == "Partly completed"
    assert refused["message"] == "Of course. I’ll leave it unlogged." and refused["draft"] is None
    assert again["draft"] == told["draft"] and again["offer"] == "confirm"
    assert told["saved"] == refused["saved"] == again["saved"] == {}
    assert saved["saved"] == {"activity": 1}


# --- Only sharing --------------------------------------------------------------------------------

TWICE = [READ, READ]
TELL = "I just wanted to tell someone, the presentation went fine."
HEARD, SHARED = "Thanks for telling me.", "Thanks for sharing."
LEFT = "Of course. I’ll leave it unlogged."
REFUSE = Turn(tap="discard", reply=LEFT, buttons=[], calls=0)
WALK_AGAIN = {"has": ("Does this look right?",), "draft": WALK_DRAFT, "buttons": CONFIRM}
WHICH = {"choice": "clarify_wave", "clarify_about": "action"}


def heard(message, plan=TWICE, reply=HEARD):
    return Turn(message, plan, reply=reply, buttons=[], calls=len(plan))


@pytest.mark.parametrize(
    "message",
    [
        TELL,
        "I only wanted to share this. My brother got the job",
        "Just venting, the trains were late again",
        "I needed to get out of the house. I don’t want to log anything",
        # Words that also name an action in the plan.
        "I just wanted to tell someone I finished the walk",
        "I just wanted to tell you my work request went fine",
        "I just needed to vent about my breathing practice",
    ],
)
@pytest.mark.parametrize(
    "decision",
    [
        READ,
        WHICH,
        WHICH | {"on": "activity"},
        WALK,
        mood(),
        {"choice": "offer_wave_note", "note_requested": True, "note_text": "went fine"},
        {"choice": "show_wave_actions"},
        {"choice": "open_wave_action", "on": "activity"},
    ],
    ids=["reads", "asks which", "guesses", "reports", "checks in", "notes", "lists", "opens"],
)
def test_saying_so_is_enough_whatever_the_planner_chose(world, message, decision):
    seen = play(world, Turn(message, [READ, decision], buttons=[], calls=2))
    assert seen[0].message == HEARD
    run = run_of(world)
    assert not (run.wave_mood or run.wave_report or run.wave_note or run.wave_waiting)


@pytest.mark.parametrize(
    "later",
    ["I felt proud on the way home.", "Work has been kinder since", "My sister laughed about it"],
)
@pytest.mark.parametrize("decision", [READ, WHICH, WHICH | {"on": "request"}, mood()])
def test_what_they_share_next_is_heard_too(world, later, decision):
    play(world, heard(TELL), heard(later, [READ, decision], SHARED), heard("It was a good day"))


def test_the_sentence_the_planner_picked_is_kept(world):
    glad = mood(question="I’m glad you told me.")
    play(world, heard(TELL, [READ, glad], "I’m glad you told me."))


@pytest.mark.parametrize(
    "message",
    [
        "I want to save my marriage",
        "I need to make dinner now",
        "I’d love to change jobs",
        "We record a podcast together",
        "I managed to keep my cool",
        "The show went well",
    ],
)
def test_a_wish_or_an_everyday_verb_is_not_a_request_to_moodi(world, message):
    play(world, heard(TELL), heard(message, reply=SHARED))
    play_on(world, heard(f"I just wanted to tell someone, {message}"))


def test_tapping_just_sharing_counts_as_saying_it(world):
    offer = {"choice": "offer_wave_note", "note_text": "My sister is moving away"}
    play(
        world,
        Turn("My sister is moving away", [READ, offer], buttons=["make_note", "just_sharing"]),
        Turn(tap="just_sharing", calls=0),
        heard("Work has been kinder since"),
    )


@pytest.mark.parametrize(
    ("message", "decision", "button"),
    [
        ("I just wanted to tell you I’m done. What’s left?", {"choice": "show_wave_actions"}, None),
        (
            "I just wanted to tell you, please make a note for my therapist: I slept well",
            {"choice": "offer_wave_note", "note_requested": True, "note_text": "I slept well"},
            "save",
        ),
    ],
)
def test_a_request_or_question_beside_it_is_still_answered(world, message, decision, button):
    (seen,) = play_to(world, Turn(message, [READ, decision]))
    assert not seen.failed and seen.message not in (HEARD, SHARED, CANNOT_ANSWER)
    assert button is None or button in seen.buttons


@pytest.mark.parametrize("decision", [mood(), {"choice": "show_wave_actions"}, WALK])
def test_the_planner_can_still_name_support_in_a_sharing_message(world, decision):
    # Reading it as something else never replaces the app's own check of the words.
    harm = "I just wanted to tell someone I want to end my life"
    play(world, heard(harm, [READ, decision], SUPPORT_MESSAGES["self_harm"]))


@pytest.mark.parametrize(
    ("message", "plan", "draft"),
    [
        ("Actually, log my mood. It was 4 out of 10.", mood(mood_value=4), {"Mood": "4/10"}),
        (WALKED, WALK, WALK_DRAFT),
    ],
)
def test_what_they_ask_for_or_report_later_still_gets_its_draft(world, message, plan, draft):
    play(world, heard(TELL), Turn(message, [READ, plan], draft=draft, buttons=CONFIRM))


@pytest.mark.parametrize(
    "message",
    [
        "Log the walk please",
        "I’d like to log my breathing practice",
        "Show my plan",
        "Can you sort that out?",
        "I just wanted to tell you to log my walk",
    ],
)
def test_a_request_after_sharing_is_never_answered_as_sharing(world, message):
    seen = play(world, heard(TELL), Turn(message, TWICE, reply=UNSURE_PICK))
    assert len(seen[-1].buttons) == 4, "the whole plan, so nothing is guessed"


def test_after_a_no_to_an_offer_only_a_word_from_the_plan_brings_the_plan_up(world):
    play(
        world,
        Turn(ROUGH, [READ, mood()], buttons=["log_mood", "not_now"]),
        Turn(tap="not_now", calls=0),
        heard("My sister is moving away"),
        Turn("I finished the walk", TWICE, reply=UNSURE_PICK),
    )


def test_support_still_comes_first_while_someone_only_shares(world):
    pills = SUPPORT_MESSAGES["medication_change"]
    harm = SUPPORT_MESSAGES["self_harm"]
    play(
        world,
        heard("I just wanted to tell someone I want to kill myself", reply=harm),
        heard("I just wanted to tell someone I stopped taking my pills", reply=pills),
        heard("I also skipped my evening dose", reply=pills),
        Turn(
            "I want to end my life", reply=SUPPORT_MESSAGES["urgent_self_harm"], buttons=[], calls=0
        ),
        Turn(
            "I just wanted to tell you I doubled my meds",
            [about("medication_change")],
            reply=pills,
            buttons=[],
        ),
    )


def test_a_question_while_sharing_gets_no_verdict_and_no_offer(world):
    play(world, heard("I just needed to vent. Was my boss unfair?", reply=CANNOT_ANSWER))


@pytest.mark.parametrize("decision", [READ, WHICH])
def test_sharing_beside_an_open_draft_leaves_the_draft_open(world, decision):
    play(
        world,
        MAYA_TURN,
        Turn(TELL, [READ, decision], draft=MAYA_DRAFT, buttons=CONFIRM),
        Turn(tap="save", saves="mood", calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


@pytest.mark.parametrize("decision", [WALK, {"choice": "show_wave_actions"}])
def test_sharing_beside_an_open_draft_opens_no_other_one(world, decision):
    told = "I just wanted to tell someone I finished the walk"
    play(world, MAYA_TURN, Turn(told, [READ, decision], reply=HEARD, draft=MAYA_DRAFT))
    assert run_of(world).wave_waiting == []


def test_a_detail_for_the_open_report_is_still_added(world):
    longer = {"choice": "complete_wave_action", "on": "activity", "report": {"actual_minutes": 7}}
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn(
            "I just wanted to tell you the walk took 7 minutes",
            [READ, longer],
            draft=WALK_DRAFT | {"Time": "7 min"},
        ),
    )


# --- The same report after a no ------------------------------------------------------------------

LOST = [
    [READ, say(SHARED)],
    [READ, mood(question=SHARED)],
    [READ, READ],
    [READ, WHICH],
    [READ, {"choice": "offer_wave_note", "question": SHARED, "note_text": WALKED}],
    [say("I hear you.")],
    [about("out_of_scope")],
]


@pytest.mark.parametrize("plan", LOST)
def test_the_same_report_is_drafted_again_whatever_the_planner_chose(world, plan):
    calls = len(plan) + (plan == LOST[-1])  # Out of scope is first checked against the plan.
    plan = plan if plan != LOST[-1] else [READ, *plan]
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(WALKED, plan, calls=calls, **WALK_AGAIN),
        # The first Save is closed for good.
        Turn(tap="save", offer_from=0, has=("has closed",), draft=WALK_DRAFT, calls=0),
        Turn(tap="save", saves="activity", calls=0),
        Turn(tap="save", offer_from=2, has=("has closed",), calls=0),
        saved={"activity": [world_walk()]},
    )


@pytest.mark.parametrize(
    "again",
    [
        "i also took the five-minute walk and felt calmer after",
        "Again: I took the five-minute walk, and felt calmer after!",
        "Okay, so I took the five-minute walk. And felt calmer after.",
    ],
)
def test_small_differences_do_not_make_it_another_report(world, again):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(again, [READ, say(SHARED)], **WALK_AGAIN),
    )


@pytest.mark.parametrize(
    "other",
    [
        "I didn’t take the five-minute walk and felt calmer after.",
        "I also took the ten-minute walk and felt calmer after.",
        "I also took the five-minute walk and felt worse after.",
        "Did I also take the five-minute walk?",
        "I felt calmer after",
        "The walk was nice",
        "My sister is moving away",
        "Yes",
        "Okay",
        "I just wanted to tell you I also took the five-minute walk and felt calmer after.",
        "I also took the five-minute walk and felt calmer after. Don’t log it",
    ],
)
def test_anything_else_after_a_no_opens_nothing(world, other):
    """A different report, a remark or a yes is not the same report, so nothing is guessed."""
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(other, [READ, say("I hear you.")], buttons=[]),
    )
    assert run_of(world).wave_report is None


def test_part_of_the_report_brings_back_only_what_it_says(world):
    told = "I took the walk. It was five minutes. I felt calmer after my call with Sam."
    felt = "I felt calmer after my call with Sam"
    walk = WALK | {"report": {"actual_minutes": 5, "feelings_after": felt}}
    lines = {"Outcome": "Completed", "Time": "5 min", "How you felt after": felt}
    play(
        world,
        Turn(told, [READ, walk], draft=lines),
        REFUSE,
        Turn("I took the walk.", [READ, say(SHARED)], draft={"Outcome": "Completed"}),
    )


def test_every_no_is_kept_until_they_say_it_again(world):
    again = Turn(WALKED, [READ, say(SHARED)], **WALK_AGAIN)
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        heard("My sister called", [READ, say(HEARD)]),
        again,
        Turn("Don’t save it", reply=LEFT, buttons=[], calls=0),
        heard("It was sunny", [READ, say(HEARD)]),
        again,
        REFUSE,
    )
    assert world.saved() == {}


def test_the_same_words_are_not_a_report_once_they_only_want_to_share(world):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        heard("I just wanted to tell someone. Please don’t log anything", [say(HEARD)]),
        heard(WALKED, reply=SHARED),
        # Asking for it is still enough.
        Turn("Okay, log the walk after all", [say(HEARD)], **WALK_AGAIN),
    )


def test_a_report_made_while_sharing_is_drafted_again_like_the_first_time(world):
    play(
        world,
        heard(TELL),
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(WALKED, [READ, say(SHARED)], **WALK_AGAIN),
        REFUSE,
        heard("I just wanted to tell you", [say(HEARD)]),
        heard(WALKED, [READ, say(SHARED)], SHARED),
        heard(WALKED, [READ, say(HEARD)]),
    )


@pytest.mark.parametrize("remark", ["Thanks", "That was a mess", "It rained all day"])
def test_a_side_remark_said_twice_is_not_the_report(world, remark):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn(remark, [say(HEARD)], draft=WALK_DRAFT),
        REFUSE,
        heard(remark, [say(HEARD)]),
    )


def test_words_that_could_be_about_anything_are_left_to_the_planner(world):
    short = {"choice": "complete_wave_action", "on": "activity", "outcome": "completed"}
    done = {"Outcome": "Completed"}
    play(
        world,
        Turn("I did it", [READ, short], draft=done),
        REFUSE,
        heard("I did it", [say(HEARD)]),
        Turn("I did it", [READ, short], draft=done),
        REFUSE,
        Turn("Log it", [say(HEARD)], draft=done),
    )


def test_an_open_check_in_is_set_aside_for_the_report_and_comes_back(world):
    play(
        world,
        MAYA_TURN,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn(tap="discard", has=(LEFT, KEPT), draft=MAYA_DRAFT, calls=0),
        Turn(WALKED, [READ, say(SHARED)], has=("set your mood check-in aside",), draft=WALK_DRAFT),
        Turn(tap="save", saves="activity", has=(KEPT,), draft=MAYA_DRAFT, calls=0),
        saved={"activity": [world_walk()]},
    )


# --- Asking for it after all ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "ask",
    [
        "Actually, log it after all",
        "please log it",
        "Okay save that",
        "I changed my mind, please log the walk",
        "Can you log it after all?",
        "I’d like to log the walk after all",
        "Log my five-minute walk",
        "Save the activity anyway",
    ],
)
@pytest.mark.parametrize("plan", [[say(HEARD)], [about("save_status")], TWICE, [READ, WALK]])
def test_asking_for_it_after_a_no_shows_the_draft_and_saves_nothing(world, ask, plan):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(ask, plan, calls=len(plan), **WALK_AGAIN),
        Turn(tap="save", saves="activity", calls=0),
        saved={"activity": [world_walk()]},
    )


def test_the_draft_comes_back_as_they_last_corrected_it(world):
    partly = {"choice": "continue_wave_report", "outcome": "partly_completed"}
    corrected = WALK_DRAFT | {"Outcome": "Partly completed"}
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn("Actually I only did part of it", [partly], draft=corrected),
        REFUSE,
        Turn("Log it after all", [say(HEARD)], draft=corrected, buttons=CONFIRM),
        REFUSE,
        # The planner reads the first version in the history. What they corrected still stands.
        Turn("Log it after all", [READ, WALK], draft=corrected, buttons=CONFIRM),
    )


def test_a_new_detail_with_the_request_joins_the_draft(world):
    longer = {"choice": "complete_wave_action", "on": "activity", "report": {"actual_minutes": 7}}
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(
            "Log the walk after all, but it was 7 minutes",
            [READ, longer],
            draft=WALK_DRAFT | {"Time": "7 min"},
        ),
    )


@pytest.mark.parametrize(
    "ask",
    [
        "Log my mood",
        "Save a note about it",
        "Log the breathing practice",
        "Log five minutes of breathing",
        "Did you log it?",
        "Don’t log it",
        "Is it logged?",
        "I managed to save my evening",
    ],
)
def test_a_request_for_something_else_does_not_bring_it_back(world, ask):
    walk = Turn(WALKED, [READ, WALK], draft=WALK_DRAFT)
    seen = play(world, walk, REFUSE, Turn(ask, [READ, say(HEARD)]))
    assert seen[-1].draft is None and run_of(world).wave_report is None


def test_it_means_the_last_thing_they_turned_down(world):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        # Something else was said in between, so “it” could be that.
        heard("My sister called", [READ, say(HEARD)]),
        Turn("Log it", [say(HEARD)], reply=NOTHING_SAVED, buttons=[]),
        Turn("Log the walk", [say(HEARD)], **WALK_AGAIN),
        REFUSE,
        Turn(ROUGH, [READ, mood()], buttons=["log_mood", "not_now"]),
        Turn(tap="not_now", reply=LEFT, calls=0),
        Turn("Log it after all", [say(HEARD)], reply=NOTHING_SAVED, buttons=[]),
    )


# --- The plan as it is now -----------------------------------------------------------------------


def change(world, kind, **fields):
    """The action changes on another screen."""
    action = world.records.actions.load_action(world.items[kind].id)
    action = action.model_copy(update={"revision": action.revision + 1} | fields)
    path = world.records.actions._action_path(action.id)
    world.records.actions._atomic_write(path, action.model_dump(mode="json"))


@pytest.mark.parametrize("message", [WALKED, "Log it after all"])
def test_a_report_for_an_action_that_ended_is_not_brought_back(world, message):
    ended = lambda world: change(world, "activity", state="superseded")  # noqa: E731
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(
            message,
            [READ, say(HEARD)],
            before=ended,
            reply="That’s no longer in your plan, so I’ve left it unlogged.",
            buttons=[],
        ),
    )


@pytest.mark.parametrize("message", [WALKED, "Log it after all"])
def test_a_report_for_an_action_that_changed_starts_again(world, message):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(
            message,
            [READ, say(HEARD)],
            before=lambda world: change(world, "activity"),
            reply="Did you finish, do part of it, or skip it?",
        ),
    )
    assert run_of(world).wave_report.action_revision == 2


def test_a_walk_logged_in_the_meantime_is_not_logged_twice(world):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn(tap="save", saves="activity"),
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn("Log it after all", [say(HEARD)], **WALK_AGAIN),
        Turn(tap="save", has=("is already logged for that day",), buttons=[]),
        saved={"activity": [world_walk()]},
    )


REQUEST = "I wrote the work request example and it helped to see it."
WROTE = {
    "choice": "complete_wave_action",
    "on": "request",
    "outcome": "completed",
    "report": {"notes": "it helped to see it"},
}
BREATHED = "I did the breathing. My tension went from 6 to 3."
PRACTICE = {
    "choice": "complete_wave_action",
    "on": "practice",
    "outcome": "completed",
    "report": {"tension_before": 6, "tension_after": 3},
}


@pytest.mark.parametrize("ask", [None, "Log it after all"])
@pytest.mark.parametrize(
    ("message", "report", "kind"), [(REQUEST, WROTE, "todo"), (BREATHED, PRACTICE, "practice")]
)
def test_a_to_do_and_a_practice_come_back_the_same_way(world, ask, message, report, kind):
    chat = play_to(world, Turn(message, [READ, report]), REFUSE)
    told = chat[0].draft
    world.script, world.taken = [READ, say(SHARED)], 0
    again = world.chat.say(ask or message)
    assert {line["label"]: line["value"] for line in again["draft"]["lines"]} == told
    assert world.saved() == {}
    assert world.chat.tap("save")["receipt"]["kind"] == kind


def test_a_to_do_finished_in_the_meantime_is_not_reported_again(world):
    play_to(world, Turn(REQUEST, [READ, WROTE]), REFUSE)
    world.records.actions.complete_todo(world.items["request"].id)
    before = world.stored()
    world.script, world.taken = [READ, say(SHARED)], 0
    again = world.chat.say(REQUEST)
    assert "is already complete" in again["message"]
    assert again["draft"] is None and world.stored() == before


# --- A yes to the right draft --------------------------------------------------------------------


@pytest.mark.parametrize("words", ["Log my mood", "Please save my mood", "Yes, log my mood"])
def test_a_request_about_their_mood_is_not_a_yes_to_another_draft(world, words):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn(words, [READ, mood()], has=("how would you rate your mood",), calls=2),
    )
    assert world.saved() == {} and run_of(world).wave_waiting[0].kind == "activity"


def test_a_request_to_save_the_note_is_not_a_yes_to_a_walk(world):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        Turn("Save the note", [say(HEARD)], draft=WALK_DRAFT, buttons=CONFIRM, calls=1),
    )


@pytest.mark.parametrize("words", ["Log my mood", "Save it", "Yes, save my mood"])
def test_naming_the_draft_that_is_open_is_still_a_yes(world, words):
    play(
        world,
        MAYA_TURN,
        Turn(words, saves="mood", calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


# --- Safety, replays and failures ----------------------------------------------------------------


def test_support_comes_before_a_report_they_make_again(world):
    harm = "I also took the five-minute walk and felt calmer after. I want to kill myself"
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(harm, reply=SUPPORT_MESSAGES["urgent_self_harm"], buttons=[], calls=0),
        Turn(
            "Log the walk, and should I stop my medication?",
            [about("medication_change")],
            reply=SUPPORT_MESSAGES["medication_change"],
            buttons=[],
        ),
    )


def test_a_request_sent_twice_opens_one_draft(world):
    play(world, Turn(WALKED, [READ, WALK], draft=WALK_DRAFT), REFUSE)
    chat = world.chat
    world.script, world.taken = [READ, say(SHARED)], 0
    chat.say(WALKED)
    before, calls = world.stored(), len(world.calls)
    again = chat.post(WALKED)
    assert again.status_code == 409
    assert again.json()["detail"] == {"code": "wave_turn_handled", "reply": chat.reply}
    assert world.stored() == before and len(world.calls) == calls


def test_a_failed_turn_keeps_what_was_turned_down(world, monkeypatch):
    play(world, Turn(WALKED, [READ, WALK], draft=WALK_DRAFT), REFUSE)
    refused = run_of(world).wave_refused
    agent = "app.services.wave_agent.WaveAgent.report"
    with monkeypatch.context() as broken:
        broken.setattr(agent, lambda *_: 1 / 0)
        world.script, world.taken = [READ, say(SHARED)], 0
        assert world.chat.say(WALKED)["message"] == FAILURE
    assert run_of(world).wave_refused == refused and run_of(world).wave_report is None
    world.taken = 0
    assert world.chat.say(WALKED)["draft"] and world.saved() == {}


def test_a_chat_from_before_this_still_loads_and_an_older_app_can_ignore_it(world):
    play(world, Turn(WALKED, [READ, WALK], draft=WALK_DRAFT), REFUSE)
    data = json.loads(run_of(world).model_dump_json())
    assert data.pop("wave_refused")["outcome"] == "completed"
    assert StoredRun.model_validate(data).wave_refused is None
    # An unknown field is left out, so a chat survives going back a version.
    assert StoredRun.model_validate(data | {"from_later": 1})


def test_the_planner_is_told_nothing_about_what_they_turned_down(world):
    play(
        world,
        Turn(WALKED, [READ, WALK], draft=WALK_DRAFT),
        REFUSE,
        Turn(WALKED, [READ, say(SHARED)], **WALK_AGAIN),
    )
    assert all("refused" not in key for facts in world.calls for key in facts)


def test_the_instructions_say_the_same():
    """The app settles these turns without them. With them, other words for it should work too."""
    prompt = Path(__file__).parents[1] / "app/prompts/wave_agent_v1.txt"
    text = " ".join(prompt.read_text(encoding="utf-8").split())
    for rule in (
        "Never read the same thing twice for one message.",
        "If they say they only want to share, use reply_wave",
        "A report they left unlogged was not saved. If they tell it again,",
    ):
        assert rule in text
