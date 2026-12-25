"""When a friendly reminder line may be shown. Every person here is fictional."""

import pytest

from app.schemas.reminder_context import ReminderContextReply
from app.services.reminder_grounding import (
    UngroundedReminderError,
    grounded_text,
    is_sensitive,
    is_usable,
)

WALK = "I'll take a 10-minute walk after work to make space for myself."
SPACE = "to make space for myself"
STEP = "10-minute walk. Take a 10-minute walk after work"
PLAIN = "This one is for you."


def write(text, reason=SPACE, *sources, step=STEP):
    reply = ReminderContextReply(reason=reason, text=text)
    return grounded_text(reply, sources or [WALK], step=step)


def refuse(text, reason=SPACE, *sources, step=STEP):
    with pytest.raises(UngroundedReminderError):
        write(text, reason, *sources, step=step)


@pytest.mark.parametrize(
    "text",
    [
        "You wanted a little space that's just for you. This walk could be it.",
        "Remember wanting some room to breathe? Maybe now's a good time.",
        "This 10-minute walk is one for you. Ready when you are.",
        "A bit of space, all yours. Fancy that walk?",
    ],
)
def test_a_friendly_line_can_use_its_own_words(text):
    assert write(f"  {text}\n") == text


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("to give yourself a pause", "Take a walk after work to give yourself a pause."),
        ("so I can settle", "I'll do box breathing before meetings so I can settle."),
        ("because I want calmer evenings", "I'll email because I want calmer evenings."),
        ("because my evenings feel rushed", "I'll walk because my evenings feel rushed."),
        ("to have something that's mine.", "I’ll sketch to have something that’s mine."),
        ("to clear my head", "I'm going to walk to clear my head."),
        ("to clear my head", "I want to walk to clear my head."),
        ("to clear my head", "I'll go to the park to clear my head."),
    ],
)
def test_a_stated_reason_supports_a_line(reason, source):
    assert write(PLAIN, reason, source) == PLAIN


@pytest.mark.parametrize(("text", "reason"), [(None, SPACE), (" ", SPACE), (PLAIN, None), ("", "")])
def test_no_reason_or_no_line_means_there_is_nothing_to_add(text, reason):
    assert write(text, reason) is None


@pytest.mark.parametrize(
    ("text", "reason", "source"),
    [
        (
            "You wanted to feel rushed. Do not feel rushed.",
            "I don't want to feel rushed",
            "I don't want to feel rushed.",
        ),
        (
            "You wanted to feel rushed, not make space for yourself.",
            "I don't want to feel rushed, I want to make space for myself",
            "I don't want to feel rushed, I want to make space for myself.",
        ),
        ("You wanted to talk to Alex.", "talk to Alex", "I want to talk to Alex."),
    ],
)
def test_the_reversals_and_name_from_the_independent_review_are_refused(text, reason, source):
    refuse(text, reason, source, step="Walk")
    # Better wording cannot rescue the same evidence.
    refuse(PLAIN, reason, source, step="Walk")


@pytest.mark.parametrize(
    "source",
    [
        "I don’t want to feel rushed.",
        "I'll walk to relax, not to feel rushed.",
        "I never get to feel rushed.",
        "I'll walk instead of working to feel rushed.",
        "I'm worried I'll start to feel rushed.",
        "I hate to feel rushed.",
        "My evenings tend to feel rushed.",
        "I used to feel rushed.",
        "I'll walk, but maybe to feel rushed.",
        "I'll walk if I get to feel rushed.",
        "Would you walk to feel rushed?",
        "She asked me to feel rushed.",
        "I'd like you to feel rushed.",
        "I'll walk. That isn't what I want. I want to feel rushed.",
    ],
)
def test_a_source_that_could_mean_the_opposite_is_never_evidence(source):
    assert not is_usable(source)
    refuse(PLAIN, "to feel rushed", source)


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("feel rushed", "I'll walk because my evenings feel rushed."),
        ("my evenings feel rushed", "I'll walk because my evenings feel rushed."),
        ("because I love my sister", "I'll cook because I love my sister's recipes."),
        ("to make space", WALK),
        ("to make space for others", WALK),
        ("ake space for myself", WALK),
        ("I'll take a 10-minute walk after work to make space for myself", WALK),
        ("to the park", "I'll walk to the park."),
        ("so I'll walk", "My evenings feel rushed, so I'll walk."),
        ("To rest, I'll walk with my neighbour", "To rest, I'll walk with my neighbour."),
        ("to work late", "I'll walk because my boss wants me to work late."),
        ("to work late", "My boss wants me to work late."),
        ("to work late", "I'll walk because my boss needs people to work late."),
        ("to sleep", "I'll read to get the kids to sleep."),
        ("to sleep", "I struggle to sleep."),
        ("para descansar", "Voy a caminar para descansar."),
    ],
)
def test_a_reason_has_to_be_stated_and_whole(reason, source):
    refuse(PLAIN, reason, source)


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("to talk to Alex", "I'll call to talk to Alex."),
        ("because Alex asked me", "I'll walk because Alex asked me."),
        ("to see my friend O'Neill", "I'll walk to see my friend O'Neill."),
        ("to walk 20 minutes", "I'll walk to walk 20 minutes."),
        ("because I should move more", "I'll walk because I should move more."),
        ("because we agreed on it", "I'll walk because we agreed on it."),
        ("to be home by 18:00", "I'll walk to be home by 18:00."),
        ("to ask about my medication", "I'll walk to ask about my medication."),
    ],
)
def test_a_reason_with_a_name_old_amount_schedule_or_pressure_is_refused(reason, source):
    refuse(PLAIN, reason, source)


@pytest.mark.parametrize(
    "text",
    [
        "You didn't want to feel rushed.",
        "Don't put off your walk.",
        "Less noise, more space for you.",
        "This walk is for you and Alex.",
        "Time for that 20-minute walk.",
        "Time for a couple of walks.",
        "Your walk is waiting for you today.",
        "Your walk every evening gives you space.",
        "You should take this walk.",
        "You'll feel better after this walk.",
        "I'm glad you chose this walk.",
        "We can take this walk together.",
        "She asked you to take this walk.",
        "A walk for when you feel hopeless.",
        "Your walk helps with depression.",
        "See https://example.test for your walk.",
        "Your walk on {{date:2026-12-10}} is for you.",
        "This walk is for you. " * 8,
    ],
)
def test_a_line_with_a_clear_problem_is_refused(text):
    refuse(text)


def test_a_line_never_repeats_a_name_from_the_plan():
    source = "I'll call Alex to plan the trip."
    for text in ("Alex and the trip are waiting.", "That trip with alex sounded fun."):
        refuse(text, "to plan the trip", source, step="Call Alex")
    assert write("That trip sounded fun. Ready to plan it?", "to plan the trip", source)


@pytest.mark.parametrize(
    "topic",
    ["How the two walks went.", "Whether to visit your brother.", "My morning routine."],
)
def test_a_session_line_builds_on_one_whole_topic(topic):
    text = "This was on your mind. Worth talking it through."
    assert write(text, topic, topic, step="") == text


def test_a_session_line_may_repeat_an_amount_from_its_topic():
    topic = "How the two walks went."
    assert write("Those two walks were on your mind.", topic, topic, step="")
    refuse("Those three walks were on your mind.", topic, topic, step="")


@pytest.mark.parametrize(
    ("reason", "topic"),
    [
        ("Alex's move.", "Alex's move."),
        ("Your call with Alex.", "Your call with Alex."),
        ("your evenings feel", "How rushed your evenings feel."),
        ("Whether to end it all.", "Whether to end it all."),
        (SPACE, WALK),
    ],
)
def test_an_unclear_session_topic_is_refused(reason, topic):
    refuse(PLAIN, reason, topic, step="")


@pytest.mark.parametrize(
    ("text", "sensitive"),
    [
        ("Ask about my medication", True),
        ("Write down when the panic attack starts", True),
        ("Call the crisis line", True),
        ("Whether to end it all", True),
        ("I'll walk because I feel hopeless", True),
        ("I'll walk to feel numb", True),
        ("Finish the form before the deadline", False),
        ("Walk when I feel anxious or stressed", False),
        ("Tidy the kitchen table", False),
    ],
)
def test_recognizes_agreements_that_stay_out_of_generated_wording(text, sensitive):
    assert is_sensitive(text) is sensitive
