"""What a generated reminder sentence may say. Every person and session here is fictional."""

import pytest

from app.schemas.reminder_context import ReminderContextReply
from app.services.reminder_grounding import UngroundedReminderError, grounded_text, is_sensitive

WALK = (
    "10-minute walk after work",
    "I'll take a 10-minute walk after work to make space for myself.",
)
REASON = "to make space for myself"


def check(text, reason=None, sources=WALK, step=None):
    reply = ReminderContextReply(reason=reason, text=text)
    return grounded_text(reply, sources, step=sources[0] if step is None else step)


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        (
            "You chose a 10-minute walk to make space for yourself after work. "
            "Ready to take that step?",
            REASON,
        ),
        ("You wanted to make space for yourself. Would now be a good moment?", REASON),
        ("You planned a 10-minute walk after work. Ready to begin?", None),
        ("Walking after work was a step you picked.", None),
    ],
)
def test_accepts_the_step_and_a_reason_the_person_gave(text, reason):
    assert check(text, reason) == text


def test_collapses_whitespace_before_showing_the_sentence():
    assert check(" You planned a walk\n after work. ") == "You planned a walk after work."


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("You chose a walk after work, then a call with your sister.", None),
        ("You planned a 20-minute walk after work.", None),
        ("You planned two walks after work.", None),
        ("You chose a walk to sleep better.", None),
    ],
    ids=["commitment", "amount", "count", "reason"],
)
def test_rejects_details_missing_from_the_agreement(text, reason):
    with pytest.raises(UngroundedReminderError):
        check(text, reason)


def test_a_reason_must_be_quoted_from_the_agreement():
    with pytest.raises(UngroundedReminderError):
        check("You wanted to make space for yourself.", "to feel calmer at home")


def test_an_edited_step_keeps_the_reason_without_reviving_its_old_details():
    edited = ("5-minute walk", WALK[1])
    assert check("You chose a 5-minute walk to make space for yourself.", REASON, edited)
    for text, reason in (
        ("You chose a 10-minute walk.", None),
        ("You chose a walk after work.", None),
        ("You chose a 10-minute walk to make space for yourself.", WALK[1]),
    ):
        with pytest.raises(UngroundedReminderError):
            check(text, reason, edited)


def test_a_session_topic_has_to_be_quoted():
    topics = ("How the evening walks went.", "Your worry about the family visit.")
    text = "You wanted to talk about how the evening walks went."
    assert check(text, "How the evening walks went", topics, step="") == text
    for reason in (None, "Your worry about the family visit"):
        with pytest.raises(UngroundedReminderError):
            check(text, reason, topics, step="")


def test_an_unstated_reason_cannot_be_implied():
    with pytest.raises(UngroundedReminderError):
        check("You planned a walk after work because it helps.", None)


@pytest.mark.parametrize(
    "text",
    [
        "Today is the day for your walk after work.",
        "You planned your walk for Friday after work.",
        "You planned your walk after work at 18:00.",
        "You planned your walk after work at 6 p.m.",
        "You planned your walk every day after work.",
        "You planned a walk this week after work.",
    ],
)
def test_leaves_days_and_times_to_the_saved_schedule(text):
    sources = (
        "Walk after work",
        "I'll walk every day after work, at 18:00 or 6 p.m. today, on Friday and this week.",
    )
    with pytest.raises(UngroundedReminderError):
        check(text, None, sources)


@pytest.mark.parametrize(
    ("text", "source"),
    [
        ("You wanted to ask about your medication.", "I'll ask about my medication."),
        ("You planned this for your depression.", "I'll do this for my depression."),
        ("You should take a walk after work.", "I should take a walk after work."),
        ("You must take a walk after work.", "I must take a walk after work."),
        ("See https://example.test for your walk.", "See https://example.test for my walk."),
        ("You planned {{date:2026-12-10}} a walk.", "I planned {{date:2026-12-10}} a walk."),
    ],
)
def test_rejects_medical_directive_and_markup_text_even_when_it_was_said(text, source):
    with pytest.raises(UngroundedReminderError):
        check(text, None, (source,))


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("You chose to check email after dinner.", None),
        ("You wanted to feel rushed.", "I don't want to feel rushed"),
        ("You wanted to feel rushed.", "feel rushed"),
    ],
)
def test_never_reverses_something_the_person_chose_to_avoid(text, reason):
    sources = (
        "Don't check email after dinner",
        "I won't check email after dinner. I don't want to feel rushed.",
    )
    with pytest.raises(UngroundedReminderError):
        check(text, reason, sources)
    assert check("You chose not to check email after dinner.", None, sources)


@pytest.mark.parametrize(
    ("text", "sensitive"),
    [
        ("Ask about my medication", True),
        ("Write down when the panic attack starts", True),
        ("Call the crisis line", True),
        ("Walk when I feel anxious or stressed", False),
        ("Tidy the kitchen table", False),
    ],
)
def test_recognizes_agreements_that_stay_out_of_generated_wording(text, sensitive):
    assert is_sensitive(text) is sensitive


@pytest.mark.parametrize("text", [None, "", "   "])
def test_an_empty_answer_means_there_is_nothing_to_add(text):
    assert check(text) is None
