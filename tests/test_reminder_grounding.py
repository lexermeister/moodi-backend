"""Which of the person's own words may become a reminder. Every person here is fictional."""

import pytest
from pydantic import ValidationError

from app.schemas.reminder_context import ReminderContextReply
from app.services.reminder_grounding import (
    UngroundedReminderError,
    grounded_text,
    is_sensitive,
    is_usable,
)

WALK = "I'll take a 10-minute walk after work to make space for myself."


def write(reason, *sources, step="Walk"):
    return grounded_text(ReminderContextReply(reason=reason), sources, step=step)


def refuse(reason, *sources, step="Walk"):
    with pytest.raises(UngroundedReminderError):
        write(reason, *sources, step=step)


@pytest.mark.parametrize(
    ("source", "reason", "sentence"),
    [
        (WALK, "to make space for myself", "You chose this to make space for yourself."),
        (
            "Take a 10-minute walk after work to give yourself a pause.",
            "to give yourself a pause",
            "You chose this to give yourself a pause.",
        ),
        (
            "I'll do box breathing before meetings so I can settle.",
            "so I can settle",
            "You chose this so you can settle.",
        ),
        (
            "I'll email my manager because I want calmer evenings.",
            "because I want calmer evenings",
            "You chose this because you want calmer evenings.",
        ),
        (
            "I'll walk because I'm tired and my evenings feel rushed.",
            "because I'm tired and my evenings feel rushed",
            "You chose this because you're tired and your evenings feel rushed.",
        ),
        (
            "I’ll sketch to have something that’s just mine.",
            "to have something that's just mine.",
            "You chose this to have something that's just yours.",
        ),
    ],
)
def test_builds_the_sentence_around_the_persons_own_reason(source, reason, sentence):
    assert write(reason, source) == f"{sentence} Ready to take that step?"


@pytest.mark.parametrize(
    ("topic", "sentence"),
    [
        ("How the evening walks went.", "You wanted to talk about how the evening walks went."),
        (
            "Whether to visit your brother.",
            "You wanted to talk about whether to visit your brother.",
        ),
        ("My worry-free Sunday routine.", None),
        ("My morning routine.", "You wanted to talk about your morning routine."),
    ],
)
def test_builds_a_session_line_from_one_whole_topic(topic, sentence):
    if sentence is None:
        refuse(topic, topic, step="")
    else:
        assert write(topic, topic, step="") == sentence


@pytest.mark.parametrize("reason", [None, "", "  ", "."])
def test_no_reason_means_there_is_nothing_to_add(reason):
    assert write(reason, WALK) is None


# From the independent review. Each sentence used to be accepted.
REVERSED = [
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
]


@pytest.mark.parametrize(("text", "reason", "source"), REVERSED)
def test_the_reviewed_reversals_and_name_are_refused(text, reason, source):
    refuse(reason, source)
    # The model has no field for a sentence of its own, so it cannot reword or reverse a quote.
    with pytest.raises(ValidationError):
        ReminderContextReply.model_validate({"reason": reason, "text": text})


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
def test_a_source_that_could_mean_the_opposite_is_never_quoted(source):
    assert not is_usable(source)
    refuse("to feel rushed", source)


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("feel rushed", "I'll walk because my evenings feel rushed."),
        ("my evenings feel rushed", "I'll walk because my evenings feel rushed."),
        ("because I love my sister", "I'll cook because I love my sister's recipes."),
        ("because I love my sister", "I'll cook because I love my sister and her recipes."),
        ("to make space", WALK),
        ("to make space for others", WALK),
        ("to have less work and more family", "I'll walk to have more family time."),
        ("ake space for myself", WALK),
        ("I'll take a 10-minute walk after work to make space for myself", WALK),
        ("to the park", "I'll walk to the park."),
        ("so I'll walk", "My evenings feel rushed, so I'll walk."),
        ("To rest, I'll walk with my neighbour", "To rest, I'll walk with my neighbour."),
    ],
)
def test_a_reason_has_to_be_stated_and_quoted_to_the_end(reason, source):
    refuse(reason, source)


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("to work late", "I'll walk because my boss wants me to work late."),
        ("to work late", "My boss wants me to work late."),
        ("to work late", "I'll walk because my boss needs people to work late."),
        ("to sleep", "I'll read to get the kids to sleep."),
        ("because I shouted", "I'll call so I can explain because I shouted."),
        ("to sleep", "I struggle to sleep."),
    ],
)
def test_part_of_a_longer_reason_never_becomes_the_reason(reason, source):
    refuse(reason, source)


@pytest.mark.parametrize("opening", ["I'm going to walk", "I want to walk", "I'll go to the park"])
def test_an_ordinary_commitment_does_not_hide_the_reason(opening):
    assert write("to clear my head", f"{opening} to clear my head.") == (
        "You chose this to clear your head. Ready to take that step?"
    )


@pytest.mark.parametrize(
    ("reason", "source"),
    [
        ("to talk to Alex", "I'll call to talk to Alex."),
        ("because Alex asked me", "I'll walk because Alex asked me."),
        ("because of Dr. Lee", "I'll walk because of Dr. Lee."),
        ("to see my friend O'Neill", "I'll walk to see my friend O'Neill."),
    ],
)
def test_a_reason_that_may_name_someone_is_refused(reason, source):
    refuse(reason, source)


@pytest.mark.parametrize("topic", ["Alex's move.", "Your call with Alex.", "Sleep and Alex."])
def test_a_session_topic_that_may_name_someone_is_refused(topic):
    refuse(topic, topic, step="")


def test_a_session_topic_is_never_cut_short_or_treated_as_a_goal():
    topic = "How rushed your evenings feel."
    assert write(topic, topic, step="") == "You wanted to talk about how rushed your evenings feel."
    refuse("your evenings feel", topic, step="")
    refuse("to make space for myself", WALK, step="")


@pytest.mark.parametrize(
    "reason",
    [
        "to walk today",
        "to walk every day",
        "to be home by 18:00",
        "to rest this week",
        "to walk 20 minutes",
        "to take two walks",
        "because I should move more",
        "because I must move more",
        "because we agreed on it",
        "to ask about my medication",
        "to ease my depression",
        "to read https://example.test",
        "to rest on {{date:2026-12-10}}",
        "to " + "rest and " * 20 + "rest",
    ],
)
def test_leaves_out_schedules_amounts_pressure_medical_details_and_markup(reason):
    refuse(reason, f"I'll walk {reason}.")


def test_an_amount_may_only_repeat_the_current_step():
    source = "I'll walk to have 10 quiet minutes."
    reason = "to have 10 quiet minutes"
    assert write(reason, source, step="Walk for 10 minutes")
    refuse(reason, source, step="Walk for 5 minutes")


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
