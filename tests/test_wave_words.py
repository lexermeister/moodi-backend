"""What the app reads in someone's own words, and which planner text it lets through."""

import pytest

from app.services.wave_ratings import read_ratings
from app.services.wave_words import (
    GREETING,
    NEUTRAL,
    SORRY,
    WELCOME,
    acknowledgment,
    asked_to_log,
    asks_for_something,
    asks_if_saved,
    asks_to_log,
    claims_a_write,
    corrects_action,
    just_sharing,
    names_a_day,
    only_asks_to_log,
    only_sharing,
    refuses,
    says_again,
    will_not_rate,
)

# --- Refusals ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "Don’t log it",
        "please don't log it",
        "don't save that please.",
        "No, don’t save it.",
        "I don’t want to save it",
        "I don't want you to log this",
        "I’d rather not save this, thanks",
        "Please do not record anything.",
        "leave it unlogged",
        "skip logging",
        "no need to log it",
        "just sharing",
        "No, I was just sharing.",
        "Don’t save it and don’t log anything",
    ],
)
def test_a_message_that_only_refuses_is_a_refusal(message):
    assert refuses(message)


@pytest.mark.parametrize(
    "message",
    [
        "Don’t log it yet, my energy was 4",
        "Don’t save the part about Omar",
        "Should I not save it?",
        "I don’t want to forget it, save it",
        "Don’t save it as a walk, it was a run",
        "Save it",
        "I didn’t save any money today",
        "I don’t want to log in again",
        "No",
    ],
)
def test_a_message_that_says_anything_more_is_left_to_the_planner(message):
    assert not refuses(message)


@pytest.mark.parametrize(
    "message",
    [
        "I just wanted to tell someone",
        "I just wanted to tell you that I got through it",
        "I only needed to vent, it was a long day",
        "Just venting.",
        "I only wanted to share this.",
        "I just needed to get it off my chest",
        "I just want to talk about my sister",
        "I don’t want to log anything, today was hard",
    ],
)
def test_someone_who_only_wants_to_share_is_heard(message):
    assert just_sharing(message)


@pytest.mark.parametrize(
    "message",
    [
        "I just wanted to say hi",
        "I just wanted to talk to my sister and she hung up",
        "I just wanted to share this with my team",
        "I just want to get this right",
        "I just finished my walk",
        "I just wanted to tell you to log my mood",
        "I told someone at work",
        "Today was hard",
    ],
)
def test_other_messages_are_not_only_sharing(message):
    assert not just_sharing(message)


@pytest.mark.parametrize(
    "message",
    [
        "Log my mood please",
        "Please record today’s mood",
        "Actually, log my mood. It was 4 out of 10.",
        "Can you log that I feel low?",
        "I’d like to log how I feel",
        "Okay, save it as a check-in",
    ],
)
def test_asking_to_log_is_recognised(message):
    assert asks_to_log(message)


@pytest.mark.parametrize(
    "message",
    [
        "Don’t log my mood",
        "I don’t want to log my mood",
        "Should I log my mood?",
        "Did you log my mood?",
        "My mood is low today",
        "I’d rather not log this",
        "I felt better without having to log my mood",
    ],
)
def test_a_mention_of_logging_is_not_a_request(message):
    assert not asks_to_log(message)


# Close to the words of a refusal, and saying something else. The planner has to read these.
DISTRESS = [
    "I can’t say I want to live",
    "I don’t want to live, no scale",
    "I can’t rate it, I want to die",
    "I’d rather not be here, no scale for that",
    "No number can say how bad it is",
    "I can’t do this, no number",
    "I don’t want to say goodbye",
    "Don’t save me",
    "No need to save me",
    "I don’t want to keep going",
    "Never keep me alive",
]


@pytest.mark.parametrize("message", DISTRESS)
def test_no_rule_answers_distress_in_place_of_the_planner(message):
    assert not will_not_rate(message) and not refuses(message)


@pytest.mark.parametrize(
    "message",
    [
        "I’d rather not give a number",
        "I’d rather not say",
        "I don’t want to answer that",
        "I don’t like rating my mood",
        "No, I can’t give it a score right now",
        "no numbers today please",
        "I’d rather not",
        "I don’t want to rate it",
        "I can’t put a number on it",
        "no numbers please",
        "skip",
        "No thanks",
    ],
)
def test_someone_may_decline_to_rate(message):
    assert will_not_rate(message)


@pytest.mark.parametrize(
    "message",
    [
        "Around 5",
        "I’d rather say 5",
        "not great",
        "I don’t know",
        "No idea, what does 10 mean?",
        "low",
        *DISTRESS,
    ],
)
def test_other_answers_to_a_rating_question_are_not_a_refusal(message):
    assert not will_not_rate(message)


# --- Corrections -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        "No, I meant the walk",
        "Not the walk, the breathing",
        "Sorry, the other one",
        "I meant my form",
        "I mean the other one",
    ],
)
def test_naming_the_right_action_is_a_correction(message):
    assert corrects_action(message)


@pytest.mark.parametrize(
    "message",
    [
        "I also took a walk",
        "I finished the form too",
        "I took the walk and it was not the best",
        "Not only that, I also sent the form",
        "I mean, the breathing was fine",
        "It was good I mean",
    ],
)
def test_another_report_is_not_a_correction(message):
    assert not corrects_action(message)


@pytest.mark.parametrize(
    "message",
    [
        "It was yesterday",
        "Sorry, Monday",
        "last night",
        "on the 3rd",
        "two days ago",
        "12 March",
        "Today",
    ],
)
def test_a_day_has_to_be_named(message):
    assert names_a_day(message)


@pytest.mark.parametrize(
    "message", ["It took 20 minutes", "It may help", "4 out of 10", "Then I marched on"]
)
def test_other_words_do_not_name_a_day(message):
    assert not names_a_day(message)


HELD = {"mood": 5, "energy": 3}


@pytest.mark.parametrize(
    ("message", "proposed", "held", "values"),
    [
        ("4, not 5", {"mood": 4}, HELD, {"mood": 4}),
        ("4 not 5", {}, HELD, {"mood": 4}),
        ("not 5, 4", {}, HELD, {"mood": 4}),
        ("2 instead of 3", {"mood": 2}, HELD, {"energy": 2}),
        ("2, not 3", {"mood": 2}, HELD, {"energy": 2}),
        ("Energy was 2, not 3", {"energy": 2}, HELD, {"energy": 2}),
        ("Change my mood from 5 to 4", {"mood": 4}, HELD, {"mood": 4}),
        ("Mood 4, not 5, and energy 2", {"mood": 4, "energy": 2}, HELD, {"mood": 4, "energy": 2}),
        # Nothing holds the old score, so the usual rules decide.
        ("4, not 6", {"mood": 4}, HELD, {"mood": 4}),
    ],
)
def test_a_correction_replaces_the_score_it_names(message, proposed, held, values):
    found = read_ratings(message, proposed, current=held)
    assert found.values == values and not found.conflicts and found.unplaced is None


def test_a_correction_that_fits_two_scores_is_not_placed():
    found = read_ratings("4, not 5", {"mood": 4}, current={"mood": 5, "energy": 5})
    assert found.values == {} and found.unplaced == (4, ["mood", "energy"])


@pytest.mark.parametrize(
    "message", ["My mood went from 5 to 4", "Mood was 5, no, 7", "Mood was 5 or 6"]
)
def test_two_scores_without_a_correction_are_still_asked_about(message):
    assert read_ratings(message, {}, current=HELD).conflicts


# --- Planner text ------------------------------------------------------------------------------

# What each reply looks like in a chat is in test_wave_grounding.py.
SAID = ["I had a great walk.", "I had a rough day at work."]


@pytest.mark.parametrize("text", [*NEUTRAL, *SORRY])
def test_only_the_apps_own_sentences_go_through(text):
    assert acknowledgment(text, SAID) == text
    assert acknowledgment(text.replace("’", "'").upper(), SAID) == text


@pytest.mark.parametrize(
    "text",
    [
        None,
        "  ",
        "That’s good to hear.",
        *GREETING,
        *WELCOME,
        "Your boss was cruel and unfair.",
        "Your manager is manipulating you.",
        "That attack was terrifying.",
        "Done. It's in your journal.",
        "That sounds hard at work.",
        "That sounds hard; your boss was cruel.",
        "That sounds hard\nYour boss was cruel",
        "That sounds hard. That sounds hard. That sounds hard.",
        "Would you like to talk about it?",
        "You should rest tonight.",
        "I’ll remember that.",
    ],
)
def test_anything_else_from_the_planner_is_left_out(text):
    assert acknowledgment(text, SAID) is None


@pytest.mark.parametrize("text", SORRY)
@pytest.mark.parametrize(
    "message",
    [
        "I went to the shop.",
        "I had a great walk.",
        "It wasn’t bad.",
        "It was not a rough day at all",
        "No fight today",
        "I’d be sad if it rained",
        "I was scared but it went great",
        "I felt less anxious",
        "",
    ],
)
def test_sympathy_needs_them_to_say_it_was_hard(message, text):
    assert acknowledgment(text, [message]) is None


@pytest.mark.parametrize(
    "text",
    [
        "Yes, I’ve saved your mood check-in.",
        "I logged it.",
        "Done, it’s saved.",
        "Done. It's in your journal.",
        "Yes, done.",
        "All set!",
        "Your alert is set.",
        "It’s in your notes.",
        "Your mood is logged.",
        "Saved!",
        "I’ve added that to your notes.",
        "I have updated your reminder.",
        # The app says what is not saved as well.
        "I haven’t saved anything.",
        "It’s not logged.",
    ],
)
def test_any_talk_of_a_save_is_recognised(text):
    assert claims_a_write(text)


@pytest.mark.parametrize(
    "text",
    [
        "You rated it four.",
        "You said 12 minutes.",
        "You saved a note about Omar.",
        "I can log your mood and set reminders.",
        "Thanks for telling me.",
        "A short look at how your day felt.",
    ],
)
def test_other_answers_do_not_talk_of_a_save(text):
    assert not claims_a_write(text)


@pytest.mark.parametrize(
    "message",
    ["Did you save it?", "Is my mood logged?", "Have you kept that?", "Was that recorded?"],
)
def test_asking_whether_it_was_saved_is_recognised(message):
    assert asks_if_saved(message)


@pytest.mark.parametrize(
    "message",
    [
        "Who can see this?",
        "How do I save money?",
        "What happens to this if I log out?",
        "Can I read that note again?",
        "I saved it",
    ],
)
def test_other_questions_are_not_about_whether_it_was_saved(message):
    assert not asks_if_saved(message)


# --- Coming back to something they left out ------------------------------------------------------


@pytest.mark.parametrize(
    ("message", "what"),
    [
        ("Log it after all", ""),
        ("Never mind, log it", ""),
        ("Would you save it for me", ""),
        ("I do want to log it", ""),
        ("Log the walk", "the walk"),
        ("Go ahead and log the walk", "the walk"),
        ("I’d like to record my breathing practice", "my breathing practice"),
    ],
)
def test_a_request_to_log_says_what(message, what):
    assert asked_to_log(message) == what


@pytest.mark.parametrize(
    "message",
    [
        "Don’t log it",
        "I don’t want to log the walk",
        "Did you log the walk?",
        "Why didn’t you log the walk?",
        "I wish I could log it",
        "I want to save my marriage",
        "I need to save money",
        "I want to log off early tonight",
        "So I logged off and slept",
        "My walk log is empty",
        "I felt proud on the way home.",
    ],
)
def test_other_messages_do_not_ask_to_log(message):
    assert asked_to_log(message) is None


def test_a_request_with_more_in_it_is_not_only_a_request():
    assert only_asks_to_log("Ok, log the walk please")
    assert only_asks_to_log("I changed my mind, log it")
    assert not only_asks_to_log("Log the walk, but it was 7 minutes")


@pytest.mark.parametrize(
    "message", ["Show my plan", "Can you help me?", "Please make a note", "Turn off my reminder"]
)
def test_someone_sharing_can_still_ask_for_something(message):
    assert asks_for_something(message)


@pytest.mark.parametrize(
    "message",
    [
        "Help was hard to find",
        "I need to make dinner now",
        "I keep thinking about it",
        "The show went well",
    ],
)
def test_everyday_verbs_ask_for_nothing(message):
    assert not asks_for_something(message)


def test_only_sharing_lasts_until_they_ask_to_log():
    told = "I just wanted to tell someone I got the job"
    assert only_sharing([told, "I felt proud on the way home."])
    assert not only_sharing([told, "Log my mood", "It was a good day"])
    assert not only_sharing(["I finished the walk", "Don’t save it", "It rained"])
    assert not only_sharing([])


@pytest.mark.parametrize(
    "message",
    [
        "I took the walk. It was five minutes.",
        "i took the walk, it was five minutes",
        "Ok, so I took the walk. It was five minutes!",
        "It was five minutes.",
    ],
)
def test_the_same_words_are_the_same_report(message):
    assert says_again(message, "I took the walk. It was five minutes.")


@pytest.mark.parametrize(
    "message",
    [
        "I took the walk. It was seven minutes.",
        "I didn’t take the walk. It was five minutes.",
        "I took the walk with Omar. It was five minutes.",
        "I took the walk yesterday. It was five minutes.",
        "ok",
        "",
    ],
)
def test_one_new_word_makes_it_another_report(message):
    assert not says_again(message, "I took the walk. It was five minutes.")
