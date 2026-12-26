"""Ratings come from the person's own numbers, and each one stays with the measure they named."""

import pytest

from app.services.wave_ratings import read_ratings

MAYA = "Mood was 5 out of 10, and my energy was 3 out of 10."


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (MAYA, {"mood": 5, "energy": 3}),
        ("mood 5 energy 3", {"mood": 5, "energy": 3}),
        ("Energy: 3, mood: 5", {"mood": 5, "energy": 3}),
        ("5/10 mood and 3/10 energy", {"mood": 5, "energy": 3}),
        ("I'd say 5 for mood, 3 for energy", {"mood": 5, "energy": 3}),
        ("My mood and energy were 5 and 3", {"mood": 5, "energy": 3}),
        ("Mood and energy were both four", {"mood": 4, "energy": 4}),
        ("My mood today was about a seven", {"mood": 7}),
        ("Log my mood as four", {"mood": 4}),
        ("Motivation 6, sleep quality 8", {"motivation": 6, "sleep_quality": 8}),
        ("Mood 10/10", {"mood": 10}),
        ("Mood was 0", {"mood": 0}),
    ],
)
def test_stated_ratings_survive_a_planner_that_drops_or_swaps_them(message, expected):
    assert read_ratings(message, {}).values == expected
    # A planner that swaps two measures cannot move a number the person placed.
    names = list(expected)
    swapped = dict(zip(names, reversed(expected.values()), strict=True))
    result = read_ratings(message, swapped)
    assert result.values == expected and not result.conflicts


@pytest.mark.parametrize(
    "message",
    [
        "I felt great",
        "I feel like a million bucks, energy was low",
        "Mood was 5 out of 12",
        "Mood was 7.5",
        "Mood was -3",
        "My mood lifted after 5 minutes",
        "I slept 6 hours",
        "Sleep was 7 hours",
        "My energy came back at 4pm",
        "Energy at 30%",
    ],
)
def test_a_number_that_is_not_a_rating_is_never_used(message):
    guess = {"mood": 5, "energy": 7, "sleep_quality": 6, "motivation": 4}
    result = read_ratings(message, guess)
    assert result.values == {} and result.conflicts == {}


@pytest.mark.parametrize(
    ("message", "proposed", "conflicts"),
    [
        ("Mood was 5. No, mood was 7.", {"mood": 7}, {"mood": [5, 7]}),
        ("Mood was 5 or 6", {"mood": 5}, {"mood": [5, 6]}),
        ("My mood went from 3 to 7", {}, {"mood": [3, 7]}),
        ("Mood 3-4", {"mood": 3}, {"mood": [3, 4]}),
        ("Mood was 5 this morning and 7 tonight", {"mood": 7}, {"mood": [5, 7]}),
    ],
)
def test_two_scores_for_one_measure_are_a_question_not_a_choice(message, proposed, conflicts):
    result = read_ratings(message, proposed)
    assert result.conflicts == conflicts and "mood" not in result.values


def test_only_the_conflicting_measure_is_held_back():
    result = read_ratings("Mood was 5, no, 7. Energy was 3.", {"mood": 7, "energy": 3})
    assert result.values == {"energy": 3} and result.conflicts == {"mood": [5, 7]}


def test_a_plain_number_answers_the_measure_that_was_asked_about():
    for message in ("3", "Three out of ten.", "maybe a 3", "I'd say 3"):
        assert read_ratings(message, {"mood": 3}, asking="energy").values == {"energy": 3}
    # Words that name a measure win over the question.
    named = read_ratings("Actually my mood was 6", {"mood": 6}, asking="energy")
    assert named.values == {"mood": 6}
    # A number inside a story is not an answer unless the planner reads it as one.
    assert read_ratings("I saw 3 friends", {}, asking="energy").values == {}


def test_one_number_is_not_stretched_over_two_measures():
    assert read_ratings("5 today", {"mood": 5, "energy": 5}).values == {"mood": 5}
    both = read_ratings("Both were 5", {"mood": 5, "energy": 5})
    assert both.values == {"mood": 5, "energy": 5}
