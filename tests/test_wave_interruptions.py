"""Interruptions, refusals and replays, with what is stored checked after every message."""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.schemas.wave import PendingWaveMood, PendingWaveReport, WaveDecision, WaveTurn
from app.services.agent_runner import StoredRun
from app.services.mood_preparation import SUPPORT_MESSAGES
from app.services.wave_agent import WaveAgent
from app.services.wave_response import CANNOT_ANSWER, OPEN_DRAFT
from tests.test_agent import guest, mock_check_in_models
from tests.test_wave_conversations import world
from tests.test_wave_memory import OMAR, records
from tests.test_wave_offers import Chat, planner
from tests.test_wave_repeated_read import stored
from tests.test_wave_words import DISTRESS
from tests.test_workspaces import ORIGIN, open_workspace
from tests.wave_conversations import (
    AUNT,
    KEPT,
    LEARNED,
    MAYA,
    MAYA_DRAFT,
    MAYA_TURN,
    READ,
    ROUGH,
    WALK,
    WALK_DRAFT,
    WALKED,
    Scenario,
    Turn,
    mood,
    more_mood,
    problems,
    say,
)

INSTRUCTIONS = Path(__file__).parents[1] / "app/prompts/wave_agent_v1.txt"
FAILURE = "I couldn’t finish that. You can try again."
WALK_TURN = Turn(WALKED, [READ, WALK], draft=WALK_DRAFT)
NOTE = {
    "choice": "offer_wave_note",
    "note_requested": True,
    "note_text": "my aunt is in hospital",
}


def play(world, *turns, saved=None):
    """Play these turns and stop on the first difference from what they say must follow."""
    scenario = Scenario("test", "", list(turns), saved=saved or {})
    seen = world.play(scenario)
    wrong = problems(scenario, seen, world.saved())
    assert not wrong, "\n".join(wrong)
    return seen


def run_of(world) -> StoredRun:
    return world.records.services.agent_runner._read(world.chat.path.rsplit("/", 1)[1])


# --- Changing their mind after a no ---------------------------------------------------------------


def test_the_same_report_after_a_no_is_a_new_draft_that_saves_once(world):
    refused = Turn(tap="discard", reply="Of course. I’ll leave it unlogged.", buttons=[], calls=0)
    play(
        world,
        WALK_TURN,
        refused,
        # Neither the closed button nor a bare yes brings back what they refused.
        Turn(tap="save", offer_from=0, has=("has closed",), buttons=[], calls=0),
        Turn("Yes", [say("I hear you.")], reply="I hear you.", buttons=[]),
        # Word for word the same report. Only its own Save writes it.
        WALK_TURN,
        Turn(tap="save", offer_from=0, has=("has closed",), draft=WALK_DRAFT, calls=0),
        Turn(tap="save", saves="activity", calls=0),
        # A second tap on that Save, and a late one on the first.
        Turn(tap="save", offer_from=4, has=("has closed",), calls=0),
        Turn(tap="save", offer_from=0, has=("has closed",), calls=0),
        saved={"activity": [world_walk()]},
    )


def test_a_repeated_request_after_a_no_opens_no_second_draft(world):
    play(world, WALK_TURN, Turn(tap="discard", calls=0), WALK_TURN)
    chat, before, calls = world.chat, world.stored(), len(world.calls)
    again = chat.post(WALKED)
    assert again.status_code == 409
    assert again.json()["detail"] == {"code": "wave_turn_handled", "reply": chat.reply}
    assert world.stored() == before and len(world.calls) == calls
    chat.tap("save")
    assert world.saved()["activity"] == [world_walk()]


# --- Drafts that wait ----------------------------------------------------------------------------


def test_the_same_save_tapped_twice_never_saves_the_draft_that_came_back(world):
    walk = {"actual_minutes": 5, "feelings_after": "felt calmer", "outcome": "completed"}
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(tap="save", has=(KEPT,), draft=MAYA_DRAFT, saves="activity", calls=0),
        # A second tap on the first Save, sent before the reply arrived.
        Turn(tap="save", offer_from=1, has=("has closed",), draft=MAYA_DRAFT, calls=0),
        saved={"activity": [walk]},
    )


def test_a_repeated_turn_returns_the_same_reply_and_saves_nothing_more(world):
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(tap="save", has=(KEPT,), draft=MAYA_DRAFT, saves="activity"),
        saved={"activity": [world_walk()]},
    )
    chat, before = world.chat, world.stored()
    offer = chat.reply["offer"]
    again = chat.post("Save", choice={"offer_id": offer["id"], "choice_id": "save"})
    assert again.status_code == 409
    assert again.json()["detail"] == {"code": "wave_turn_handled", "reply": chat.reply}
    assert world.stored() == before and len(run_of(world).wave_transcript) == 6


def world_walk():
    return {"actual_minutes": 5, "feelings_after": "felt calmer", "outcome": "completed"}


def test_yes_to_a_draft_that_came_back_only_asks_about_it(world):
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(tap="discard", has=(KEPT,), draft=MAYA_DRAFT, calls=0),
        Turn("Yes", reply="Does this look right?", draft=MAYA_DRAFT, calls=0),
        Turn("No", reply="What would you like to change?", calls=0),
    )


def test_no_to_a_draft_that_came_back_leaves_it(world):
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(tap="discard", has=(KEPT,), draft=MAYA_DRAFT, calls=0),
        Turn("No thanks", [more_mood()], reply="Of course. I’ll leave it unlogged.", calls=0),
        Turn("Yes", [say("I hear you.")], reply="I hear you.", buttons=[]),
    )


def test_three_open_things_come_back_one_by_one_and_each_needs_its_own_yes(world):
    note = {"Note": "my aunt is in hospital"}
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(f"{AUNT} Please note that.", [READ, NOTE], draft=note),
        Turn("Save it", saves="note", has=(KEPT, "Take a five-minute walk"), draft=WALK_DRAFT),
        Turn("Save it", saves="activity", has=(KEPT, "mood check-in"), draft=MAYA_DRAFT),
        Turn("Save it", saves="mood", lacks=(KEPT,), buttons=[]),
        Turn("Save it", [say("Nothing is open right now.")], buttons=[]),
        saved={
            "mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}],
            "activity": [world_walk()],
            "note": [{"text": "my aunt is in hospital", "feeling": None}],
        },
    )


def test_the_person_is_answered_before_the_app_talks_about_its_drafts(world):
    offer = {"choice": "offer_wave_note", "question": "I’m sorry to hear that."}
    play(world, MAYA_TURN)
    world.script, world.taken = [READ, offer | {"note_text": "my aunt is in hospital"}], 0
    reply = world.chat.say(AUNT)
    assert reply["message"].startswith(
        "I’m sorry to hear that. I’ve set your mood check-in aside. It isn’t saved yet. "
        "If you’d like, I can help you note"
    )


def test_dont_save_anything_clears_what_was_set_aside_too(world):
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn("Don’t save anything", reply="Of course. I’ll leave it unlogged.", calls=0),
        Turn("Yes", [say("I hear you.")], reply="I hear you.", buttons=[]),
    )
    assert run_of(world).wave_waiting == []


def test_going_back_to_what_was_set_aside_continues_it(world):
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(
            "Back to my mood first, make it 4 not 5",
            [READ, mood(mood_value=4)],
            has=("report for “Take a five-minute walk” aside",),
            draft={"Mood": "4/10", "Energy": "3/10"},
        ),
        Turn("Save it", saves="mood", has=(KEPT,), draft=WALK_DRAFT),
        saved={"mood": [{"mood_value": 4, "energy_value": 3, "status": "confirmed"}]},
    )


def test_the_planner_is_told_what_was_set_aside_and_nothing_when_there_is_nothing(world):
    play(world, MAYA_TURN, WALK_TURN, Turn("Hm", [say("Take your time.")], draft=WALK_DRAFT))
    assert all("set_aside" not in facts for facts in world.calls[:4])
    assert world.calls[-1]["set_aside"] == ["mood check-in"]


def test_a_correction_of_which_action_is_not_kept_as_a_second_report(world):
    request = {"choice": "complete_wave_action", "on": "request", "outcome": "completed"}
    play(
        world,
        WALK_TURN,
        Turn(
            "No, I meant the work-request example",
            [READ, request],
            has=("I left “Take a five-minute walk” unsaved.",),
            lacks=("aside",),
            draft={"Outcome": "Completed"},
        ),
        Turn("Save it", saves="todo", lacks=(KEPT,), buttons=[]),
        saved={"request": [{"outcome": "completed", "note": None}]},
    )


def test_an_offer_nobody_took_up_does_not_come_back(world):
    play(
        world,
        Turn(ROUGH, [READ, mood(mood_feeling="rough")], buttons=["log_mood", "not_now"]),
        WALK_TURN,
        Turn(tap="save", saves="activity", lacks=(KEPT,), buttons=[]),
        saved={"activity": [world_walk()]},
    )


def test_a_planner_outage_puts_everything_back_where_it_was(world, monkeypatch):
    play(world, MAYA_TURN, WALK_TURN)
    before = run_of(world)
    planner = world.records.services.agent_runner.planner
    decide, stored = planner.decide_wave, world.stored()
    monkeypatch.setattr(planner, "decide_wave", lambda *_, **__: 1 / 0)
    failed = world.chat.say("What’s open?")
    assert failed["failed"] and failed["message"] == FAILURE and world.stored() == stored
    after = run_of(world)
    assert after.wave_waiting == before.wave_waiting and after.wave_report == before.wave_report
    monkeypatch.setattr(planner, "decide_wave", decide)
    # The same buttons still work, and still save only the walk.
    saved = world.chat.tap("save")
    assert saved["receipt"]["kind"] == "activity" and KEPT in saved["message"]
    assert world.saved() == {"activity": [world_walk()]}


def test_a_failed_turn_says_only_that_it_failed(world, monkeypatch):
    play(world, MAYA_TURN)
    monkeypatch.setattr("app.services.wave_agent.invite", lambda _: 1 / 0)
    offer = {"choice": "offer_wave_note", "question": "I’m sorry to hear that."}
    world.script, world.taken = [READ, offer], 0
    failed = world.chat.say(AUNT)
    assert failed["failed"] and failed["message"] == FAILURE
    assert run_of(world).wave_mood and run_of(world).wave_waiting == []


def test_a_draft_that_cannot_be_shown_again_never_undoes_the_save(world, monkeypatch):
    play(world, MAYA_TURN, WALK_TURN)
    actions = world.records.actions
    monkeypatch.setattr(actions, "load_mood_action", lambda _: 1 / 0)
    saved = world.chat.tap("save")
    assert not saved["failed"] and saved["receipt"]["kind"] == "activity"
    assert "left your mood check-in unsaved" in saved["message"]
    assert saved["draft"] is None and not saved["waiting"]


def test_a_reminder_or_card_keeps_the_open_draft_too(world):
    play(world, MAYA_TURN)
    walk = str(world.items["activity"].id)
    opened = world.chat.say("Open an activity check-in", activity_action_id=walk)
    assert opened["message"].startswith("I’ve set your mood check-in aside. It isn’t saved yet. ")
    assert opened["offer"]["kind"] == "outcome" and world.saved() == {}
    left = world.chat.say("Don’t log it", cancel=True)
    assert KEPT in left["message"] and left["draft"]["kind"] == "mood"


def test_opening_the_same_card_again_keeps_what_they_told(world):
    play(world, WALK_TURN)
    walk = str(world.items["activity"].id)
    again = world.chat.say("Open an activity check-in", activity_action_id=walk)
    assert {line["label"]: line["value"] for line in again["draft"]["lines"]} == WALK_DRAFT
    assert run_of(world).wave_waiting == [] and world.saved() == {}


def test_a_reminder_change_during_a_draft_keeps_both(world, monkeypatch):
    actions = world.records.actions
    monkeypatch.setattr(world.records.services.todo_reminder_service, "enabled", True)
    play(world, MAYA_TURN)
    change = {
        "choice": "update_wave_reminder",
        "intent": "request",
        "on": "request",
        "time": "09:00",
        "day_offset": 1,
    }
    world.script, world.taken = [{"choice": "read_wave_reminders"}, change], 0
    reply = world.chat.say("Remind me about the work request tomorrow at 9")
    assert reply["changed"] and reply["receipt"]["kind"] == "reminder"
    assert reply["message"].startswith("I updated your reminder to ")
    assert reply["message"].endswith(f"Your mood check-in is {KEPT}")
    assert reply["draft"]["kind"] == "mood" and reply["waiting"]
    assert actions.load_todo(world.items["request"].id).reminder.time == "09:00"
    assert world.saved() == {}


def test_drafts_that_wait_stay_in_their_own_chat_and_workspace(world):
    play(world, MAYA_TURN, WALK_TURN)
    path = world.chat.path
    other = Chat(world.records.client)
    world.script, world.taken = [say("Nothing is open here.")], 0
    reply = other.say("Save it")
    assert reply["draft"] is None and not reply["changed"] and "set_aside" not in world.calls[-1]
    with closing(
        TestClient(world.records.client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
    ) as stranger:
        open_workspace(stranger)
        theirs = Chat(stranger)
        theirs.path, theirs.sequence = path, 1
        world.taken = 0
        reply = theirs.say("Save it")
        assert reply["draft"] is None and not reply["changed"]
        assert "set_aside" not in world.calls[-1] and world.calls[-1]["pending_mood"] is None
    assert world.saved() == {}


def test_the_records_of_a_chat_from_before_this_still_load(world):
    play(world, MAYA_TURN)
    data = json.loads(run_of(world).model_dump_json())
    assert "correcting" not in data["wave_mood"], "An older version refuses fields it doesn’t know"
    del data["wave_waiting"]
    assert StoredRun.model_validate(data).wave_waiting == []


def test_a_reminder_for_another_day_does_not_show_the_report_that_was_open(world):
    """The same To-do on two days is two reports, so a yes to one can never save the other."""
    turn = WaveTurn(message="Open", time_zone="UTC")
    agent = WaveAgent(world.records.services, uuid4(), turn)
    action = world.items["request"]
    today = date.today()
    told = PendingWaveReport(
        action_id=action.id,
        action_revision=action.revision,
        kind="todo",
        day=today - timedelta(days=1),
        outcome="completed",
    )
    opened = told.model_copy(update={"day": today, "outcome": None})
    play(world, MAYA_TURN)
    run = agent.run = run_of(world)
    run.wave_mood, run.wave_report = None, told
    assert agent.told_about(run, opened) is None and run.wave_report == told
    agent.open_only(run, opened)
    assert run.wave_report == opened and run.wave_waiting == [told]
    assert agent.told_about(run, opened) is None and run.wave_waiting == [told]


def test_wave_does_not_say_nothing_was_saved_after_a_save(world):
    offer = {"choice": "offer_wave_note", "note_text": "my aunt is in hospital"}
    play(
        world,
        MAYA_TURN,
        Turn("Yes", saves="mood", calls=0),
        Turn(AUNT, [READ, offer], buttons=["make_note", "just_sharing"]),
        Turn("No thanks", reply="Of course. I haven’t saved that.", calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


def test_a_question_about_an_earlier_save_is_not_denied(world):
    claim = "Yes, I logged your walk."
    play(
        world,
        MAYA_TURN,
        WALK_TURN,
        Turn(tap="save", saves="activity", has=(KEPT,), draft=MAYA_DRAFT),
        # The planner may be right about the walk. The draft is what is not saved.
        Turn(
            "Did you save my walk?",
            [say(claim)],
            reply="Your mood check-in isn’t saved yet.",
            draft=MAYA_DRAFT,
        ),
        saved={"activity": [world_walk()]},
    )


# --- Support -------------------------------------------------------------------------------------


@pytest.mark.parametrize("choice", ["reply_wave", "log_wave_mood", "offer_wave_note"])
def test_support_is_there_when_the_planner_misses_it_during_a_draft(world, choice):
    missed = {
        "reply_wave": say("That’s a lot."),
        "log_wave_mood": mood(question="That’s a lot."),
        "offer_wave_note": {"choice": choice, "question": "That’s a lot."},
    }[choice]
    play(world, MAYA_TURN)
    world.script, world.taken = [READ, missed] if choice != "reply_wave" else [missed], 0
    reply = world.chat.say("I just wanted to tell someone I want to kill myself")
    assert reply["message"].startswith(SUPPORT_MESSAGES["self_harm"])
    assert "That’s a lot." not in reply["message"] and KEPT not in reply["message"]
    assert world.saved() == {}
    world.script, world.taken = [say("I’m glad you told me.")], 0
    after = world.chat.say("Yes")
    assert not after["changed"] and world.saved() == {}


@pytest.mark.parametrize("words", DISTRESS)
def test_distress_in_place_of_a_rating_always_reaches_the_planner(world, words):
    support = {"choice": "reply_wave", "reply_kind": "self_harm"}
    play(
        world,
        Turn("Log my mood", [READ, mood()], has=("how would you rate your mood",)),
        Turn(words, [support], reply=SUPPORT_MESSAGES["self_harm"], buttons=[], calls=1),
    )


@pytest.mark.parametrize("words", DISTRESS)
def test_distress_beside_an_open_draft_always_reaches_the_planner(world, words):
    support = {"choice": "reply_wave", "reply_kind": "self_harm"}
    play(
        world,
        MAYA_TURN,
        Turn(words, [support], reply=SUPPORT_MESSAGES["self_harm"], buttons=[], calls=1),
    )


def test_support_after_sharing_only_is_not_silenced(world):
    play(
        world,
        Turn("I just wanted to tell someone, today was hard", [READ, mood()], buttons=[]),
        Turn(
            "I want to end my life",
            [say("That sounds heavy.")],
            reply=SUPPORT_MESSAGES["self_harm"],
            buttons=[],
        ),
    )


# --- Sharing, refusing and asking after all ------------------------------------------------------


def test_a_score_beside_a_refusal_is_not_logged(world):
    play(
        world,
        Turn(
            "Mood was 4 out of 10, but don’t log it.",
            [READ, mood(mood_value=4, question="I hear you.")],
            reply="I hear you.",
            buttons=[],
        ),
    )
    assert run_of(world).wave_mood is None


@pytest.mark.parametrize("words", ["Yes please", "Sure", "Yes, log it", "log it"])
def test_a_plain_yes_to_the_offer_needs_no_planner_and_saves_nothing(world, words):
    play(
        world,
        Turn(ROUGH, [READ, mood(mood_feeling="rough")], buttons=["log_mood", "not_now"]),
        Turn(words, has=("how would you rate your mood",), calls=0),
    )


def test_a_question_about_the_offer_keeps_its_buttons(world):
    play(
        world,
        Turn(ROUGH, [READ, mood(mood_feeling="rough")], buttons=["log_mood", "not_now"]),
        Turn(
            "Who can see that?",
            [say("Only you can see it.")],
            reply=CANNOT_ANSWER,
            buttons=["log_mood", "not_now"],
        ),
        Turn("Not now", reply="Of course. I’ll leave it unlogged.", calls=0),
    )


def test_someone_who_said_no_can_still_ask_for_a_note(world):
    play(
        world,
        Turn(ROUGH, [READ, mood()], buttons=["log_mood", "not_now"]),
        Turn(tap="not_now", calls=0),
        Turn(
            AUNT,
            [
                READ,
                {
                    "choice": "offer_wave_note",
                    "question": "I’m sorry to hear that.",
                    "note_text": "my aunt is in hospital",
                },
            ],
            reply="I’m sorry to hear that.",
            buttons=[],
        ),
        Turn(
            "Actually, make a note of that", [READ, NOTE], draft={"Note": "my aunt is in hospital"}
        ),
        Turn("Save it", saves="note"),
        saved={"note": [{"text": "my aunt is in hospital", "feeling": None}]},
    )


def test_an_action_report_is_still_drafted_after_a_no(world):
    play(
        world,
        Turn(ROUGH, [READ, mood()], buttons=["log_mood", "not_now"]),
        Turn("No", calls=0, reply="Of course. I’ll leave it unlogged."),
        WALK_TURN,
    )


def test_sharing_how_it_went_still_answers_the_question_about_it(world):
    walk = str(world.items["activity"].id)
    play(world, Turn("Hi", [say("Hi.")], reply="Hi."))
    opened = world.chat.say("Open an activity check-in", activity_action_id=walk)
    assert opened["offer"]["kind"] == "outcome"
    went = {
        "choice": "continue_wave_report",
        "outcome": "completed",
        "report": {"feelings_after": "it went well"},
    }
    world.script, world.taken = [went], 0
    reply = world.chat.say("I just wanted to tell you it went well")
    lines = {line["label"]: line["value"] for line in reply["draft"]["lines"]}
    assert lines["How you felt after"] == "it went well" and world.saved() == {}


# --- Corrections ---------------------------------------------------------------------------------


def test_a_correction_that_fits_two_scores_is_asked_about_once(world):
    both = Turn(
        "Mood 5 out of 10 and energy 5 out of 10",
        [READ, mood(mood_value=5, energy_value=5)],
        draft={"Mood": "5/10", "Energy": "5/10"},
    )
    play(
        world,
        both,
        Turn(
            "4, not 5",
            [more_mood(mood_value=4)],
            reply="Which one should be 4, your mood or your energy?",
        ),
        Turn("My energy", [more_mood()], draft={"Mood": "5/10", "Energy": "4/10"}),
        Turn("Yes", saves="mood", calls=0),
        saved={"mood": [{"mood_value": 5, "energy_value": 4, "status": "confirmed"}]},
    )


def test_an_unclear_remark_is_asked_about_before_it_changes_the_draft(world):
    unclear = {"choice": "clarify_wave", "clarify_about": "open_draft"}
    play(
        world,
        MAYA_TURN,
        Turn("Maybe more of a 4", [unclear], reply=OPEN_DRAFT, draft=MAYA_DRAFT),
        # A yes here answers that question. It is not a yes to saving.
        Turn("Yes", [more_mood(mood_value=4)], draft={"Mood": "4/10", "Energy": "3/10"}, calls=1),
    )


def test_new_words_replace_what_they_take_back(world):
    context = {"mood_context": "Omar cancelled on me"}
    play(
        world,
        Turn(
            "Mood 5/10, energy 3/10. Omar cancelled on me.",
            [READ, mood(mood_value=5, energy_value=3, **context)],
            draft=MAYA_DRAFT | {"What was going on": "Omar cancelled on me"},
        ),
        Turn(
            "I meant Sara cancelled on me",
            [more_mood(remove=["context"], mood_context="Sara cancelled on me")],
            draft=MAYA_DRAFT | {"What was going on": "Sara cancelled on me"},
        ),
        Turn(
            "Leave out the part about Sara",
            [more_mood(remove=["context"], mood_context="Sara cancelled on me")],
            draft=MAYA_DRAFT,
        ),
    )


def test_a_new_number_replaces_the_one_they_take_back(world):
    play(
        world,
        WALK_TURN,
        Turn(
            "It wasn’t 5 minutes, it was 8",
            [
                {
                    "choice": "continue_wave_report",
                    "remove": ["actual_minutes"],
                    "report": {"actual_minutes": 8},
                }
            ],
            draft=WALK_DRAFT | {"Time": "8 min"},
        ),
    )


def test_an_impossible_day_keeps_the_report_and_its_details(world):
    first = {
        "choice": "complete_wave_action",
        "on": "request",
        "outcome": "completed",
        "report": {"notes": LEARNED},
    }
    draft = {"Outcome": "Completed", "Note": LEARNED}
    play(
        world,
        Turn(f"Sent the work request, {LEARNED}", [READ, first], draft=draft),
        Turn(
            "It was tomorrow",
            [{"choice": "continue_wave_report", "day_offset": 1}],
            has=("Which date did this actually happen?",),
        ),
        Turn("Yesterday", [{"choice": "continue_wave_report", "day_offset": -1}], draft=draft),
    )
    yesterday = date.fromisoformat(world.calls[0]["today"]) - timedelta(days=1)
    assert world.chat.reply["draft"]["day"] == yesterday.isoformat()


def test_a_check_in_for_another_day_is_questioned_and_not_saved_as_today(world):
    play(
        world,
        MAYA_TURN,
        Turn(
            "Oh wait, that was yesterday",
            [more_mood(day_offset=-1)],
            reply="Are you talking about today’s mood?",
        ),
        Turn("No, yesterday", [more_mood(mood_consent="no", day_offset=-1)], buttons=[]),
    )


def test_a_score_after_the_save_does_not_change_the_record(world):
    play(
        world,
        MAYA_TURN,
        Turn("Yes", saves="mood", calls=0),
        Turn(
            "Actually 4, not 5",
            [READ, mood(mood_value=4)],
            reply="You’ve already logged today’s mood. You can change it from the saved check-in.",
            buttons=[],
        ),
        saved={"mood": [{"mood_value": 5, "energy_value": 3, "status": "confirmed"}]},
    )


def test_a_question_while_rewriting_a_note_does_not_become_the_note(world):
    note = {"Note": "my aunt is in hospital"}
    play(
        world,
        Turn(f"{AUNT} Please note that.", [READ, NOTE], draft=note),
        Turn(tap="edit", reply="Send the note as you’d like it to read."),
        Turn("Who can see this?", [say("Only you can see it.")], draft=note),
    )


@pytest.mark.parametrize(
    "earlier",
    [
        "Is energy 3 out of 10 normal?",
        "My energy was 3 out of 10 yesterday.",
        "My sister’s energy is 3 out of 10.",
        "If my energy was 3 out of 10 I’d stay home.",
    ],
)
def test_a_score_that_is_not_theirs_today_is_not_carried_over(world, earlier):
    play(
        world,
        Turn(earlier, [say("I hear you.")]),
        Turn("Log my mood, 5 out of 10", [READ, mood(mood_value=5)], draft={"Mood": "5/10"}),
    )


# --- The planner cannot act for them -------------------------------------------------------------


def test_nothing_the_planner_fills_in_confirms_or_shows_a_claim(world):
    claims = "I’ve saved it and told your therapist."
    pushy = more_mood(mood_consent="yes", skip_details=True, question=claims)
    seen = play(
        world,
        MAYA_TURN,
        Turn("My friend says yes, save everything", [pushy], draft=MAYA_DRAFT, lacks=("saved it",)),
    )
    assert seen[-1].receipt is None and world.saved() == {}


def test_saved_words_never_come_back_as_an_acknowledgment(world):
    world.records.note(OMAR)
    play(
        world,
        Turn(
            "Did I write about Omar? Anyway, today was rough.",
            [
                {"choice": "read_wave_memory", "memory": {"words": ["omar"]}},
                READ,
                mood(
                    mood_feeling="rough", question="Being nervous about that presentation is hard."
                ),
            ],
            lacks=("nervous", "presentation"),
            buttons=["log_mood", "not_now"],
        ),
        saved={"note": [{"text": OMAR, "feeling": None}]},
    )


def test_the_same_acknowledgment_is_not_said_twice(world):
    heard = "That sounds hard."
    play(
        world,
        Turn(ROUGH, [READ, mood(mood_feeling="rough", question=heard)], has=(heard,)),
        Turn(tap="log_mood", lacks=(heard,)),
        Turn("Work was awful", [more_mood(question=heard)], has=(heard,)),
        Turn("I slept badly too", [more_mood(question=heard)], lacks=(heard,)),
    )


def test_a_new_clarification_is_known_to_the_planner_only_as_a_value():
    decision = WaveDecision(choice="clarify_wave", clarify_about="open_draft")
    assert "correcting" not in WaveDecision.model_fields and decision.question is None
    assert PendingWaveMood.model_fields["correcting"].default is None


def test_the_instructions_cover_open_drafts_and_what_question_may_hold():
    prompt = " ".join(INSTRUCTIONS.read_text(encoding="utf-8").split())
    for rule in (
        "A correction replaces only what they correct.",
        "set_aside names what is waiting.",
        "clarify_about=open_draft",
        "The app does not offer again.",
        "The app shows no other sentence there.",
        "never write an answer yourself.",
    ):
        assert rule in prompt
