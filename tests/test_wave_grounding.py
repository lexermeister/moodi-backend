"""The planner's own sentences never reach someone who is telling Wave something.

Every check goes through the Wave endpoint with a scripted planner. The main one does not look for
bad words: the reply has to be the same whatever unsupported sentence the planner writes.
"""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
from pathlib import Path

import pytest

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


def test_a_direct_question_is_still_answered(world):
    # As before this change. These words are the planner's, so docs/wave-conversation.md lists them
    # as a known limit.
    play(world, Turn("What is a mood check-in?", [say("A short look at how your day felt.")]))
    assert world.chat.reply["message"] == "A short look at how your day felt."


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
