"""What a sentence says about a day or clock time. Several candidates mean it is not clear."""

from datetime import date, time

import pytest

from app.services.spoken_schedule import sentences, stated_days, stated_times

# A Monday, the first day of Maya's competition session.
MONDAY = date(2027, 1, 4)
SUNDAY = date(2026, 12, 27)


def days(text, session=MONDAY, context=""):
    return [sorted(item.candidates) for item in stated_days(text, session, context)]


def times(text):
    return [sorted(item.candidates) for item in stated_times(text)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Sunday, January 3", date(2027, 1, 3)),
        ("Meet Sunday, January 3, 2027, at 4 p.m.", date(2027, 1, 3)),
        ("Sunday the third of January", date(2027, 1, 3)),
        ("January 3rd", date(2027, 1, 3)),
        ("3 January 2027", date(2027, 1, 3)),
        ("on 2027-01-03", date(2027, 1, 3)),
        ("Sunday the 3rd", date(2027, 1, 3)),
        ("next Sunday", date(2027, 1, 3)),
        ("same time next week", date(2027, 1, 3)),
        ("a week from today", date(2027, 1, 3)),
        ("two weeks from today", date(2027, 1, 10)),
        ("this Thursday", date(2026, 12, 31)),
        ("tomorrow", date(2026, 12, 28)),
        ("the day after tomorrow", date(2026, 12, 29)),
    ],
)
def test_a_clear_day_has_one_reading(text, expected):
    assert days(text, SUNDAY) == [[expected]]


@pytest.mark.parametrize(
    ("text", "count"),
    [
        # Said on a Monday, "next Thursday" is this week for some people and next week for others.
        ("next Thursday", 2),
        ("Thursday next week", 1),
        ("Tuesday or Wednesday", 2),
        ("in two weeks", 7),
        ("1/2/2027", 2),
    ],
)
def test_an_unclear_day_keeps_every_reading(text, count):
    assert all(len(item) == count for item in days(text)) and days(text)


def test_a_weekday_that_does_not_match_its_date_is_no_reading_at_all():
    assert days("Sunday, January 5") == [[]]


def test_an_earlier_mention_of_the_week_makes_a_bare_weekday_unclear():
    assert days("Thursday") == [[date(2027, 1, 7)]]
    assert len(days("Thursday", context="I'm away, so we would start again in two weeks.")[0]) > 1
    assert days("Thursday", context="Let's say next week.") == [
        [date(2027, 1, 7), date(2027, 1, 14)]
    ]
    assert len(days("every Thursday")[0]) > 1


@pytest.mark.parametrize(
    "text",
    [
        "I can't do Thursday",
        "Thursday doesn't work for me",
        "instead of Thursday",
        "how are you today",
        "in the sun we sat down",
        "you may 4 times out of ten",
    ],
)
def test_a_day_that_was_ruled_out_or_never_named_is_not_stated(text):
    assert days(text) == []


def test_only_a_full_date_is_clear_without_a_session_date():
    assert days("January 3, 2027", None) == [[date(2027, 1, 3)]]
    assert days("January 3", None) == [[]]
    assert days("next Sunday", None) == [[]]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("at four in the afternoon", time(16)),
        ("at 4 p.m.", time(16)),
        ("4PM", time(16)),
        ("four pm", time(16)),
        ("at 4:30 pm", time(16, 30)),
        ("four thirty pm", time(16, 30)),
        ("half past nine in the morning", time(9, 30)),
        ("quarter to five in the evening", time(16, 45)),
        ("at 16:00", time(16)),
        ("at 09:15", time(9, 15)),
        ("at noon", time(12)),
        ("12 pm", time(12)),
        ("Thursday afternoon at three", time(15)),
        ("nine o'clock in the morning", time(9)),
    ],
)
def test_a_clear_time_has_one_reading(text, expected):
    assert times(text) == [[expected]]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("at four", [time(4), time(16)]),
        ("say half past five", [time(5, 30), time(17, 30)]),
        ("at 4:30", [time(4, 30), time(16, 30)]),
        ("Four works", [time(4), time(16)]),
    ],
)
def test_a_time_without_a_part_of_day_keeps_both(text, expected):
    assert times(text) == [expected]


@pytest.mark.parametrize(
    "text", ["around four pm", "after 4 pm", "at three or four in the afternoon", "4 pm or 5 pm"]
)
def test_a_loose_time_is_never_one_reading(text):
    assert times(text) and all(len(item) != 1 for item in times(text))


@pytest.mark.parametrize(
    "text",
    [
        "four seconds each",
        "five minutes of breathing",
        "at one point I left",
        "rate it from 0 to 10",
        "on January 3, 2027",
        "I can't do 4 pm",
    ],
)
def test_other_numbers_are_not_times(text):
    assert times(text) == []


def test_a_shortened_afternoon_does_not_end_or_join_sentences():
    assert sentences("We'll meet at 4 p.m. on Sunday. Maybe bring a note.") == [
        "we'll meet at 4 pm on sunday.",
        "maybe bring a note.",
    ]
    assert sentences("See you at 4 p.m. Maybe bring a note.") == [
        "see you at 4 pm.",
        "maybe bring a note.",
    ]
