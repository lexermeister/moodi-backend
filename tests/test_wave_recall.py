"""Which messages ask about saved records, and what they ask for. No model is involved."""

from datetime import date

import pytest

from app.schemas.wave import WaveMemorySearch
from app.services.wave_recall import FollowUp, follow_up, needs_record, read_question

TODAY = date(2026, 12, 26)  # A Saturday
SESSION = date(2026, 12, 17)


def read(message):
    return read_question(message, TODAY, lambda: SESSION)


@pytest.mark.parametrize(
    "message",
    [
        "I just had a fight with my boyfriend.",
        "I finally got it done this morning.",
        "Mood was 5 out of 10, and my energy was 3 out of 10.",
        "I tried the walk today, but I only made it to the lobby.",
        "Yesterday was awful",
        "I remember being happier last year",
        "Can you write me an essay about the Roman Empire?",
        "What should I do now?",
        "How are you?",
        "Can you note that I had a fight last night?",
        "Please remember that my sister visited yesterday",
        "Remind me to walk tomorrow at eight",
        "Can you change my reminder to the time I had last week?",
        "Prepare for my next session",
        "What’s still open?",
        "Hello",
    ],
)
def test_ordinary_messages_do_not_read_any_records(message):
    assert read(message) is None


@pytest.mark.parametrize(
    ("message", "words", "kinds"),
    [
        ("What did I say about my boyfriend?", ["boyfriend"], []),
        ("Do you remember what I told you about the presentation?", ["presentation"], []),
        ("what did i write about my sister", ["sister"], []),
        ("Did I ever finish the form?", ["form"], []),
        ("When did I last go for a walk?", ["walk"], []),
        ("What did my therapist and I agree about work?", ["work"], ["session", "action"]),
        ("Remind me what we discussed about boundaries", ["boundaries"], ["session", "action"]),
        ("How was my energy last week?", ["energy"], ["check_in"]),
        ("Have my notes mentioned Omar?", ["omar"], ["note"]),
        ("When is my next session?", [], ["upcoming"]),
        ("What do I have coming up?", [], ["upcoming"]),
    ],
)
def test_a_question_about_the_past_is_read_as_words_and_kinds_of_record(message, words, kinds):
    asked = read(message)
    assert asked.words == words and asked.kinds == kinds


@pytest.mark.parametrize(
    ("phrase", "since", "until"),
    [
        ("yesterday", "2026-12-25", "2026-12-25"),
        ("last night", "2026-12-25", "2026-12-25"),
        ("today", "2026-12-26", "2026-12-26"),
        ("this week", "2026-12-21", "2026-12-26"),
        ("last week", "2026-12-14", "2026-12-20"),
        ("last month", "2026-11-01", "2026-11-30"),
        ("in the past two weeks", "2026-12-12", "2026-12-26"),
        ("over the last 3 days", "2026-12-23", "2026-12-26"),
        ("two weeks ago", "2026-12-09", "2026-12-15"),
        ("4 days ago", "2026-12-22", "2026-12-22"),
        ("on Monday", "2026-12-21", "2026-12-21"),
        ("last Saturday", "2026-12-19", "2026-12-19"),
        ("in November", "2026-11-01", "2026-11-30"),
        ("on December 12th", "2026-12-12", "2026-12-12"),
        ("on 30 December", "2025-12-30", "2025-12-30"),
        ("on 2026-12-03", "2026-12-03", "2026-12-03"),
        ("since Monday", "2026-12-21", "2026-12-26"),
        ("since last week", "2026-12-14", "2026-12-26"),
        ("since my last session", "2026-12-17", "2026-12-26"),
        ("in my last session", "2026-12-17", "2026-12-17"),
        ("a few weeks ago", "2026-11-14", "2026-12-19"),
        ("between 1 December and 10 December", "2026-12-01", "2026-12-10"),
    ],
)
def test_dates_are_worked_out_from_today_and_never_searched_as_words(phrase, since, until):
    asked = read(f"What did I say about Omar {phrase}?")
    assert (asked.since.isoformat(), asked.until.isoformat()) == (since, until)
    assert asked.words == ["omar"]


def test_no_date_means_every_date_and_no_session_means_no_session_date():
    asked = read("What did I say about Omar?")
    assert asked.since is None and asked.until is None
    asked = read_question("What did we agree last session?", TODAY, lambda: None)
    assert asked.since is None and asked.kinds == ["session", "action"]


def test_the_word_may_is_a_month_only_when_it_is_used_as_one():
    assert read("What did I say Omar may do?").since is None
    assert read("What did I say about Omar in May?").since == date(2026, 5, 1)


def test_before_a_date_leaves_the_start_open():
    asked = read("What did I say about Omar before last week?")
    assert (asked.since, asked.until) == (None, date(2026, 12, 13))


def test_a_date_that_does_not_exist_is_not_a_date():
    assert read("What did I say about Omar on 31 November?").since is None


@pytest.mark.parametrize(
    ("message", "only_a_record"),
    [
        ("What did I say about Omar?", True),
        ("Do you remember what I told you about Omar?", True),
        ("When did I last go for a walk?", True),
        ("Did I ever finish the form?", True),
        ("When is my next session?", True),
        ("Was I too harsh with my sister?", False),
        ("What did I do wrong?", False),
        ("I already told him. Was I too harsh?", False),
    ],
)
def test_a_question_that_wants_a_person_is_not_one_only_a_record_can_answer(message, only_a_record):
    assert needs_record(message) is only_a_record


OMAR = WaveMemorySearch(words=["omar"], kinds=["note"], since=date(2026, 11, 1))


def follow(message):
    return follow_up(message, OMAR, TODAY, lambda: SESSION)


@pytest.mark.parametrize(
    "message",
    [
        "What else?",
        "what else about that",
        "Anything else?",
        "Is there anything more about him?",
        "Did I say anything else about it?",
        "What else did I say about that?",
        "Tell me more",
        "Okay, can you tell me more about that please?",
        "Any more?",
    ],
)
def test_asking_for_more_repeats_the_search_without_what_was_shown(message):
    assert follow(message) == FollowUp(OMAR, more=True, fixed=True)


@pytest.mark.parametrize(
    "message",
    [
        "When was that?",
        "When did I say that?",
        "And when was it?",
        "What date was that?",
        "How long ago was that?",
        "Say that again",
        "Can you show me that again?",
        "What did I say exactly?",
        "How did I feel about it?",
        "What was that again?",
        "Can you bring that back up?",
        "Show me that note again please",
        "When was that again?",
        "When exactly was that?",
        "When was this from?",
        "Remind me when that was",
        "Can you tell me what day that was?",
        "What day did I write that?",
        "Which day did that happen?",
        "Was that last week?",
        "What did it say?",
        "What did that note say again?",
        "Remind me what it said",
        "Show me again",
        "Can you show them to me one more time?",
        "Read it back to me",
        "Can I see that again?",
        "Can you find that again?",
        "One more time",
        "Again?",
        "Thanks, when was that?",
        "Great. When was that?",
    ],
)
def test_asking_about_what_was_shown_reads_the_same_records_again(message):
    assert follow(message) == FollowUp(OMAR, same=True, fixed=True)


@pytest.mark.parametrize(
    ("message", "changes", "fixed"),
    [
        ("What about last month?", {"since": date(2026, 11, 1), "until": date(2026, 11, 30)}, True),
        ("And before November?", {"since": None, "until": date(2026, 10, 31)}, True),
        (
            "What about last session?",
            {"kinds": ["session", "action"], "since": SESSION, "until": SESSION},
            False,
        ),
        ("And my sister?", {"words": ["sister"], "kinds": [], "since": None}, False),
        ("What about work?", {"words": ["work"], "kinds": [], "since": None}, False),
        ("Thanks. What about work?", {"words": ["work"], "kinds": [], "since": None}, False),
        (
            "What about my good friend?",
            {"words": ["good", "friend"], "kinds": [], "since": None},
            False,
        ),
    ],
)
def test_a_follow_up_changes_only_what_it_names(message, changes, fixed):
    """Only fixed words and dates may skip the model. It reads anything else for support."""
    assert follow(message) == FollowUp(OMAR.model_copy(update=changes), fixed=fixed)


@pytest.mark.parametrize(
    ("message", "changes", "fixed"),
    [
        (
            "Anything else from last month?",
            {"since": date(2026, 11, 1), "until": date(2026, 11, 30)},
            True,
        ),
        (
            "What else did I say about my sister?",
            {"words": ["sister"], "kinds": [], "since": None},
            False,
        ),
        # No word here is one to search for, but a model still has to read it.
        ("What else about being gone?", {}, False),
    ],
)
def test_more_can_also_name_a_date_or_a_subject(message, changes, fixed):
    assert follow(message) == FollowUp(OMAR.model_copy(update=changes), more=True, fixed=fixed)


@pytest.mark.parametrize(
    "message",
    [
        "Thanks",
        "And you?",
        "And then I went home",
        "And my sister came over",
        "Okay, do that",
        "That was hard",
        "What else should I do today?",
        "What about my reminders?",
        "Can you bring him back?",
        "Can you bring them back?",
        "Can you tell him?",
        "Can I see her again?",
        "I want to see him again",
        "What did he say?",
        "It happened again",
        "Not again",
        "That was last week",
        "Was that my fault?",
        "Was that normal?",
        "When will that happen?",
        "Can you show me how to breathe?",
        "Anything else I need to do?",
        "What else can you do?",
        "What about going for a walk?",
        "What about a walk?",
        "What about you?",
        "Tell me more about yourself",
        "I told Omar more about that",
        "When is my next session?",
        "Was that wrong of me?",
        "I want more time with Omar",
        "What did I say about Lena?",
    ],
)
def test_other_messages_do_not_follow_up_on_a_record(message):
    assert follow(message) is None
