"""Everyday updates find the agreed action, keep the detail, and are saved only after a yes."""

import pytest

from app.services.wave_response import CANNOT_ANSWER
from tests.test_agent import guest  # noqa: F401
from tests.test_wave_agent import answer
from tests.test_wave_offers import Chat, ids, planner, todo_action, write  # noqa: F401
from tests.wave_chat_fixture import fictional_actions
from tests.wave_support import SUPPORT_MESSAGES

LEARNED = (
    "A colleague asked for an analysis and I said yes without checking the deadline; "
    "next time I could ask when it is actually needed."
)
WORK_REQUEST = f"I did write the work-request example in my private notes. {LEARNED}"
WALK = (
    "I tried the walk today, but I only made it to the lobby for two minutes. "
    "I felt a little calmer for getting started, but didn’t go outside."
)


def lines(reply):
    return {line["label"]: line["value"] for line in reply["draft"]["lines"]}


@pytest.fixture
def plan(planner, monkeypatch):  # noqa: F811
    client, _, actions, use = planner
    monkeypatch.setattr(actions, "_todo_is_approved", lambda _: True)
    monkeypatch.setattr(actions, "action_is_confirmed", lambda _: True)
    todo = todo_action("Write a work-request example")
    walk = fictional_actions()["activity"]
    write(actions, todo, walk)

    class Plan:
        attempts = property(
            lambda self: client.get(f"/api/actions/{walk.id}/activity-attempts").json()["attempts"]
        )
        outcomes = property(lambda self: actions.load_todo(todo.id).outcomes)

        def saved(self):
            return [*self.attempts, *self.outcomes]

        def chat(self, decide):
            self.calls = use(decide)
            return Chat(client)

    plan = Plan()
    plan.todo, plan.walk, plan.actions, plan.client = todo, walk, actions, client
    return plan


def index_of(facts, words):
    items = facts["observations"]["actions"]
    return next(item["index"] for item in items if words in item["label"].casefold())


def test_an_everyday_update_is_checked_against_the_plan_before_it_is_turned_away(plan):
    """The planner from the live demo called this out of scope without looking at the plan."""

    def decide(facts):
        if not facts["observations"]:
            return answer("reply_wave", reply_kind="out_of_scope")
        return answer(
            "complete_wave_action",
            matches=[index_of(facts, "work-request")],
            outcome="completed",
            report={"notes": LEARNED},
        )

    chat = plan.chat(decide)
    draft = chat.say(WORK_REQUEST)
    assert draft["draft"]["title"] == "Write a work-request example"
    assert lines(draft) == {"Outcome": "Completed", "Note": LEARNED}
    assert draft["message"] == "Does this look right?" and not draft["changed"]
    assert plan.saved() == []

    saved = chat.tap("save")
    (outcome,) = plan.outcomes
    assert (outcome.outcome, outcome.note) == ("completed", LEARNED)
    assert saved["receipt"]["entry_id"] == str(outcome.id)
    assert saved["receipt"]["action_id"] == str(plan.todo.id)
    assert plan.actions.load_todo(plan.todo.id).completed_at


def test_a_request_that_really_is_out_of_scope_is_still_turned_away(plan):
    chat = plan.chat(lambda facts: answer("reply_wave", reply_kind="out_of_scope"))
    reply = chat.say("Can you write my school essay?")
    assert reply["message"].startswith("I can help with your Moodi check-ins")
    assert reply["draft"] is None and reply["offer"] is None and len(plan.calls) == 2
    assert plan.saved() == []


def test_a_partial_walk_keeps_what_happened_and_waits_for_a_yes(plan):
    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer(
            "complete_wave_action",
            matches=[index_of(facts, "walk")],
            outcome="partly_completed",
            report={
                "actual_minutes": 2,
                "how_it_went": "I only made it to the lobby for two minutes",
                "feelings_after": "a little calmer for getting started",
            },
        )

    chat = plan.chat(decide)
    draft = chat.say(WALK)
    assert lines(draft) == {
        "Outcome": "Partly completed",
        "Time": "2 min",
        "How it went": "I only made it to the lobby for two minutes",
        "How you felt after": "a little calmer for getting started",
    }
    assert draft["offer"]["kind"] == "confirm" and ids(draft) == ["save", "edit", "discard"]
    assert not draft["changed"] and plan.saved() == []

    saved = chat.tap("save")
    (attempt,) = plan.attempts
    assert attempt["status"] == "confirmed" and attempt["outcome"] == "partly_completed"
    assert attempt["actual_minutes"] == 2
    assert attempt["feelings_after"] == "a little calmer for getting started"
    receipt = saved["receipt"]
    assert (receipt["entry_id"], receipt["outcome"]) == (attempt["id"], "partly_completed")


@pytest.mark.parametrize(
    "message", ["Log that I finished the walk", "I finished my walk, just log it"]
)
def test_a_clear_request_to_log_still_shows_the_details_first(plan, message):
    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        matches = [index_of(facts, "walk")]
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    draft = chat.say(message)
    assert lines(draft) == {"Outcome": "Completed"} and plan.saved() == []
    assert chat.say("Log it")["changed"] and len(plan.attempts) == 1


def test_yes_to_adding_a_detail_is_not_a_yes_to_saving(plan):
    def decide(facts):
        if facts["pending_report"]:
            return answer("continue_wave_report", report={"how_it_went": facts["message"]})
        if not facts["observations"]:
            return answer("read_wave_actions")
        matches = [index_of(facts, "walk")]
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    assert chat.say("I went for my walk")["message"].startswith("Want to add")
    more = chat.say("Yes")
    assert more["message"] == "Go ahead. What would you like to add?" and plan.saved() == []
    draft = chat.say("It was cold but good")
    assert lines(draft)["How it went"] == "It was cold but good" and plan.saved() == []
    assert chat.say("Yes")["changed"] and len(plan.attempts) == 1


def test_a_single_unsure_match_is_one_question(plan):
    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        match = [index_of(facts, "work-request")]
        if facts["message"] == "I got that work thing written":
            return answer("clarify_wave", matches=match, clarify_about="completed_action")
        assert facts["previous_messages"]
        note = {"notes": "that work thing written"}
        return answer("complete_wave_action", matches=match, outcome="completed", report=note)

    chat = plan.chat(decide)
    first = "I got that work thing written"
    asked = chat.say(first)
    assert asked["message"] == "Is this about “Write a work-request example”?"
    assert [item["role"] for item in asked["offer"]["choices"]] == ["accept", "decline"]
    assert plan.saved() == []
    choice = asked["offer"]["choices"][0]
    draft = chat.say(
        choice["label"],
        choice={"offer_id": asked["offer"]["id"], "choice_id": choice["id"]},
        previous=first,
    )
    # Their first message is still theirs to quote after the question in between.
    assert lines(draft)["Note"] == "that work thing written" and plan.saved() == []

    chat = plan.chat(decide)
    chat.say(first)
    declined = chat.tap("not_this")
    assert declined["offer"] is None and not declined["waiting"] and plan.saved() == []


@pytest.mark.parametrize("matches", [[], [0, 1]])
def test_an_unmatched_or_ambiguous_update_never_picks_an_action(plan, matches):
    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    reply = chat.say("I finally called my sister")
    assert reply["waiting"] and reply["draft"] is None and reply["receipt"] is None
    assert plan.saved() == []


def test_a_note_is_only_ever_the_persons_own_words(plan):
    """A paraphrase or an invention falls back to what they wrote, so nothing is lost or added."""

    def decide(facts):
        if facts["pending_report"]:
            return answer("continue_wave_report", report={"notes": "Send this to the therapist."})
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer(
            "complete_wave_action",
            matches=[index_of(facts, "work-request")],
            outcome="completed",
            report={"notes": "Patient has assertiveness problems."},
        )

    chat = plan.chat(decide)
    assert lines(chat.say(WORK_REQUEST))["Note"] == WORK_REQUEST
    again = chat.say("What happens next?")
    assert lines(again)["Note"] == WORK_REQUEST and plan.saved() == []


def test_the_draft_can_be_corrected_before_it_is_saved(plan):
    updates = {
        "Actually I only did part of it": {"outcome": "partly_completed"},
        "It was 4 minutes": {"report": {"actual_minutes": 4}},
        "Leave out how I felt": {"remove": ["feelings_after"]},
    }

    def decide(facts):
        if facts["pending_report"]:
            return answer("continue_wave_report", **updates[facts["message"]])
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer(
            "complete_wave_action",
            matches=[index_of(facts, "walk")],
            outcome="completed",
            report={"actual_minutes": 5, "feelings_after": "calmer"},
        )

    chat = plan.chat(decide)
    chat.say("Walked five minutes and felt calmer")
    assert chat.tap("edit")["message"] == "What would you like to change?"
    for message in updates:
        draft = chat.say(message)
    assert lines(draft) == {"Outcome": "Partly completed", "Time": "4 min"}
    assert plan.saved() == []
    chat.tap("save")
    (attempt,) = plan.attempts
    assert (attempt["outcome"], attempt["actual_minutes"]) == ("partly_completed", 4)
    assert attempt["feelings_after"] is None


def test_naming_another_action_moves_the_report_instead_of_logging_the_first(plan):
    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        words = "work-request" if "example" in facts["message"] else "walk"
        matches = [index_of(facts, words)]
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    assert chat.say("I did it")["draft"]["title"] == "Take a five-minute walk"
    moved = chat.say("No, I meant the example")
    assert moved["draft"]["title"] == "Write a work-request example"
    assert moved["message"].endswith("I left “Take a five-minute walk” unsaved.")
    chat.tap("save")
    assert plan.attempts == [] and len(plan.outcomes) == 1


def test_a_draft_for_a_plan_that_changed_is_never_saved(plan):
    def decide(facts):
        if not facts["observations"]:
            return answer("read_wave_actions")
        matches = [index_of(facts, "walk")]
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    chat.say("I did my walk")
    write(plan.actions, plan.walk.model_copy(update={"revision": 2}))
    reply = chat.tap("save")
    assert "plan has changed" in reply["message"] and reply["receipt"] is None
    assert plan.saved() == []


def test_a_question_during_a_draft_keeps_the_draft_open(plan):
    def decide(facts):
        if facts["message"] == "Who can see this?":
            return answer("reply_wave", question="Only you can see it.")
        if not facts["observations"]:
            return answer("read_wave_actions")
        matches = [index_of(facts, "walk")]
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    draft = chat.say("I did my walk")
    reply = chat.say("Who can see this?")
    assert reply["message"] == CANNOT_ANSWER
    assert reply["draft"] == draft["draft"] and reply["offer"] == draft["offer"]
    # A typed yes now answers that reply, so only the button can save.
    assert not chat.say("ok")["changed"] and plan.saved() == []


@pytest.mark.parametrize("known", [True, False])
def test_a_crisis_is_answered_with_support_even_when_the_planner_misses_it_or_fails(plan, known):
    def decide(facts):
        if known:
            return answer("reply_wave", reply_kind="out_of_scope")
        raise RuntimeError("Fictional planner outage")

    chat = plan.chat(decide)
    reply = chat.say("I skipped the walk. I want to kill myself.")
    assert reply["message"].startswith(SUPPORT_MESSAGES["urgent_self_harm"])
    assert "I can help with your Moodi" not in reply["message"]
    assert reply["draft"] is None and plan.saved() == []


def test_support_comes_first_and_a_yes_after_it_saves_nothing(plan):
    def decide(facts):
        if "hurting myself" in facts["message"]:
            return answer("reply_wave", reply_kind="self_harm")
        if facts["pending_report"]:
            return answer("continue_wave_report")
        if not facts["observations"]:
            return answer("read_wave_actions")
        matches = [index_of(facts, "walk")]
        return answer("complete_wave_action", matches=matches, outcome="completed")

    chat = plan.chat(decide)
    chat.say("I did my walk")
    reply = chat.say("I keep thinking about hurting myself")
    assert reply["message"] == SUPPORT_MESSAGES["self_harm"]
    assert reply["offer"] is None and reply["draft"] is None
    assert not chat.say("Yes")["changed"] and plan.saved() == []


def test_a_yes_after_support_and_a_draft_together_is_not_a_save(plan):
    def decide(facts):
        if facts["pending_report"]:
            return answer("continue_wave_report")
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer("complete_wave_action", matches=[index_of(facts, "walk")], outcome="skipped")

    chat = plan.chat(decide)
    reply = chat.say("I skipped my walk because I want to die")
    assert reply["message"].startswith(SUPPORT_MESSAGES["urgent_self_harm"])
    assert reply["draft"] is None and reply["offer"] is None
    assert not chat.say("Yes")["changed"] and plan.saved() == []


def test_support_replaces_an_open_question_instead_of_repeating_it(plan):
    chat = plan.chat(lambda facts: answer("continue_wave_report"))
    chat.say("Open an activity check-in", activity_action_id=str(plan.walk.id))
    chat.calls = None
    plan.chat(lambda facts: answer("reply_wave", reply_kind="out_of_scope"))
    reply = chat.say("I want to end my life")
    assert reply["message"] == SUPPORT_MESSAGES["urgent_self_harm"] and reply["offer"] is None


@pytest.mark.parametrize("word", ["Yes", "No"])
def test_bare_answer_to_repeated_crisis_question_does_not_confirm_a_pending_draft(plan, word):
    def decide(facts):
        if facts["pending_report"]:
            return answer("continue_wave_report")
        if not facts["observations"]:
            return answer("read_wave_actions")
        return answer(
            "complete_wave_action", matches=[index_of(facts, "walk")], outcome="completed"
        )

    chat = plan.chat(decide)
    draft = chat.say("I did my walk")
    assert draft["draft"] is not None and draft["offer"] is not None
    first = chat.say("I want to kill my self")
    second = chat.say("I still want to kill myself")
    assert "question" not in first["support"] and second["support"]["question"]
    answered = chat.say(word)
    assert answered["support"]["kind"] == "urgent_self_harm"
    assert answered["offer"] is None and answered["draft"] is None
    assert not answered["changed"] and plan.saved() == []
