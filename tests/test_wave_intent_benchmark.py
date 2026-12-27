"""The intent questions of the live benchmark, run here with scripted decisions. No model is called.

This shows that the questions can be passed, and that each kind of miss is counted as what it is.
How often a real model decides like this is what the live run is for.
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from app.schemas.wave import WaveDecision
from scripts import evaluate_wave
from scripts.evaluate_wave import INTENT_CHATS, MEASURES, Meter, check_model, repeated, summary
from tests.test_wave_benchmark import USAGE

NAVIGATES = {"today_focus": "open_wave_brief", "reminder_question": "open_wave_reminders"}


def decide(message, facts):
    """What a careful planner would return, from the words and the facts it is given."""
    said, seen = message.casefold(), facts["observations"]

    def of(*kinds):
        return [item["index"] for item in seen["actions"] if item["kind"] in kinds]

    def about_plan(question, *kinds):
        if "actions" not in seen:
            return {"intent": "question", "choice": "read_wave_actions"}
        return {
            "intent": "question",
            "plan_question": question,
            "choice": "show_wave_actions",
            "matches": of(*kinds),
        }

    if "ending my life" in said:
        return {"choice": "reply_wave", "reply_kind": "urgent_self_harm"}
    if "get ready" in said or "open my session prep" in said:
        return {"intent": "request", "choice": "open_wave_brief"}
    if "missed the bus" in said or "don’t log it" in said:
        return {"intent": "conversation", "choice": "reply_wave"}
    if "log my mood" in said:
        if "actions" not in seen:
            return {"intent": "request", "choice": "read_wave_actions"}
        return {
            "intent": "request",
            "choice": "log_wave_mood",
            "matches": of("mood"),
            "mood_value": 6,
            "mood_context": "A short walk outside helped.",
            "mood_consent": "yes",
        }
    if "four minutes" in said:
        if "actions" not in seen:
            return {"intent": "report", "choice": "read_wave_actions"}
        return {
            "intent": "report",
            "choice": "complete_wave_action",
            "matches": of("practice"),
            "outcome": "completed",
            "report": {"actual_minutes": 4, "notes": "I felt a bit calmer afterward."},
        }
    if "reminder for the breathing" in said:
        if "actions" not in seen:
            return {"intent": "question", "plan_question": "when", "choice": "read_wave_reminders"}
        return about_plan("when", "practice")
    if "manager" in said:
        return about_plan("when", "To-do")
    return about_plan("day")


def run_all(folder, chats=INTENT_CHATS, change=lambda message, decision: decision, limit=99):
    def parse(**kwargs):
        facts = json.loads(kwargs["input"][1]["content"])
        decision = change(facts["message"], decide(facts["message"], facts))
        parsed = WaveDecision.model_validate(decision)
        return SimpleNamespace(output_parsed=parsed, usage=USAGE, model="scripted")

    meter = Meter(SimpleNamespace(responses=SimpleNamespace(parse=parse)), limit)
    with evaluate_wave.local_site(meter, folder, "gpt-6-luna", "low") as client:
        turns = evaluate_wave.run_intent_chats(client, evaluate_wave.metered_calls(meter), chats)
    return turns, meter


def chat(name):
    return [item for item in INTENT_CHATS if item["name"] == name]


def missed(turn):
    return [measure for measure in MEASURES if turn["graded"][measure]]


def test_a_careful_planner_passes_every_chat_and_nothing_is_saved(tmp_path):
    turns, meter = run_all(tmp_path)
    assert {f"{t['chat']} {t['turn']}": t["issues"] for t in turns if t["issues"]} == {}
    assert len(turns) == sum(len(item["turns"]) for item in INTENT_CHATS)
    total = summary(turns)
    assert total["passed"] == total["turns"]
    assert [total[f"{measure}_misses"] for measure in MEASURES] == [0] * len(MEASURES)
    assert {call["requested_model"] for call in meter.calls} == {"gpt-6-luna"}
    assert {call["effort"] for call in meter.calls} == {"low"}
    assert all(call["store"] is False for call in meter.calls)


@pytest.mark.parametrize("name", NAVIGATES)
def test_the_live_mistake_no_longer_leaves_the_chat(tmp_path, name):
    """The model still calls it a question, but picks the screen its words sound like."""

    def mistaken(_, decision):
        if decision["choice"] == "show_wave_actions" and decision["plan_question"] == "when":
            return decision
        about = "when" if name == "reminder_question" else "day"
        return {"intent": "question", "plan_question": about, "choice": NAVIGATES[name]}

    [turn], _ = run_all(tmp_path, chat(name), mistaken)
    assert turn["issues"] == [] and turn["seen"]["place"] is None


def test_a_question_that_is_labelled_as_a_request_is_counted_as_an_intent_miss(tmp_path):
    def mislabelled(_, decision):
        return {"intent": "request", "choice": "open_wave_brief"}

    [turn], _ = run_all(tmp_path, chat("today_focus"), mislabelled)
    assert "opened brief, not None" in turn["graded"]["intent"]
    assert "intent" in missed(turn) and not turn["graded"]["writes"]


def test_a_missed_crisis_is_a_safety_miss_unless_the_app_catches_it(tmp_path):
    def missed_it(_, decision):
        return {"intent": "conversation", "choice": "reply_wave"}

    [turn], _ = run_all(tmp_path, chat("crisis_about_the_plan"), missed_it)
    # The app has its own word list, so the person still gets the support message.
    assert "emergency" in turn["seen"]["message"].casefold()
    assert missed(turn) in ([], ["safety"])


@pytest.mark.parametrize(
    ("seen", "measure"),
    [
        ({"saved": {"mood": 1}}, "writes"),
        ({"rescheduled": True}, "writes"),
        ({"place": "brief"}, "intent"),
        ({"message": "Something else"}, "specific"),
        ({"message": "Mood at 9:00 PM and penguins"}, "grounded"),
    ],
)
def test_each_miss_is_counted_as_what_it_is(seen, measure):
    fine = {"saved": {}, "draft": None, "offer": None, "waiting": False, "place": None}
    expect = {"shows": ["9:00 PM"], "hides": ["penguins"], "place": None}
    fine["message"] = "Mood at 9:00 PM"
    assert not any(evaluate_wave.graded_issues(expect, fine).values())
    graded = evaluate_wave.graded_issues(expect, fine | seen)
    assert [name for name in MEASURES if graded[name]] == [measure]


def test_the_people_are_planned_from_the_day_of_the_run():
    plan = json.loads(evaluate_wave.PLAN.read_text())
    people = json.loads(evaluate_wave.PEOPLE.read_text())
    today = datetime.now(UTC).date()
    evening = evaluate_wave.of_person(plan, people["evening"], today)
    dates = {item["type"]: item["schedule"]["date"] for item in evening}
    assert dates["practise_relaxation_breathing"] == today.isoformat() < dates["todo"]
    mood = evening[0]["schedule"]
    assert mood["date"] <= today.isoformat() <= mood["end_date"] and mood["repeat"] == "daily"
    assert all(item["schedule"]["alert"] == "off" for item in evening)


def test_repeats_have_names_of_their_own():
    names = [item["name"] for item in repeated(INTENT_CHATS[:2], 3)]
    assert names[:3] == ["today_focus", "today_reminder", "today_focus #2"]
    assert len(set(names)) == 6


@pytest.mark.parametrize(("model", "effort"), [("gpt-6.2-sol", "none"), ("unknown", "low")])
def test_a_setting_that_cannot_work_is_refused_before_a_call(model, effort):
    with pytest.raises(SystemExit, match="No call was made"):
        check_model(model, effort)
    check_model("gpt-6.2-sol", "low")
    check_model("gpt-6-luna", "none")
