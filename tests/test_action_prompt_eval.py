from types import SimpleNamespace

from app.schemas.session_insights import SuggestedSchedule
from scripts.evaluate_action_prompt import evaluate_case

CASE = {
    "name": "mood_only",
    "turns": [{"role": "client", "text": "I will log my mood each evening."}],
    "expected_types": ["record_mood"],
}


def test_raw_prompt_evaluation_catches_wrong_type_and_duplicates():
    wrong = SimpleNamespace(
        type="practise_relaxation_breathing",
        source_ids=["S10"],
        source_excerpt="I will log my mood each evening.",
    )
    generator = SimpleNamespace(
        generate=lambda *_: SimpleNamespace(action_candidates=[wrong, wrong])
    )
    result = evaluate_case(generator, "synthetic instructions", CASE, 1)
    assert result["passed"] is False
    assert "wrong_types_or_duplicate" in result["issues"]
    assert result["types"] == ["practise_relaxation_breathing", "practise_relaxation_breathing"]


def test_prompt_evaluation_checks_source_ids_and_quote_without_repairing_output():
    wrong = SimpleNamespace(type="record_mood", source_ids=["S1"], source_excerpt="invented")
    generator = SimpleNamespace(generate=lambda *_: SimpleNamespace(action_candidates=[wrong]))
    result = evaluate_case(generator, "", CASE, 1)
    assert result["passed"] is False
    assert result["issues"] == ["invalid_source_ids"]


def test_prompt_evaluation_accepts_supported_raw_output():
    correct = SimpleNamespace(
        type="record_mood", source_ids=["S10"], source_excerpt="I will log my mood each evening."
    )
    generator = SimpleNamespace(generate=lambda *_: SimpleNamespace(action_candidates=[correct]))
    assert evaluate_case(generator, "", CASE, 1)["passed"] is True


def test_prompt_evaluation_compares_only_the_schedule_fields_a_case_names():
    turns = [{"role": "client", "text": "I'll walk at quarter past seven tomorrow."}]
    case = {"name": "walk", "turns": turns, "expected_types": ["activity"]}
    walk = SimpleNamespace(
        type="activity",
        source_ids=["S10"],
        source_excerpt=turns[0]["text"],
        suggested_schedule=SuggestedSchedule(
            date="2026-11-26", time="19:15", time_zone=None, duration_days=None
        ),
    )
    generator = SimpleNamespace(generate=lambda *_: SimpleNamespace(action_candidates=[walk]))

    def issues(expected):
        return evaluate_case(generator, "", case | {"expected_schedule": expected}, 1)["issues"]

    assert issues({"date": "2026-11-26", "time": {"any_of": ["19:00", "19:15"]}, "days": []}) == []
    assert issues({"date": "2026-11-27"}) == ["wrong_schedule_date:2026-11-26"]
    assert issues({"time_required": True}) == ["wrong_schedule_time_required:False"]
    assert issues(None) == ["wrong_schedule_presence"]


def test_prompt_evaluation_checks_the_schedule_of_each_type():
    def candidate(kind, **schedule):
        return SimpleNamespace(
            type=kind,
            source_ids=["S10"],
            source_excerpt=CASE["turns"][0]["text"],
            suggested_schedule=SuggestedSchedule(
                **{"time": None, "time_zone": None, "duration_days": None} | schedule
            ),
        )

    found = [candidate("mood", time="07:00", time_required=True), candidate("walk")]
    generator = SimpleNamespace(generate=lambda *_: SimpleNamespace(action_candidates=found))
    case = CASE | {
        "expected_types": ["mood", "walk"],
        "expected_schedules": {"mood": {"time": "19:00"}, "walk": {"time_required": True}},
    }
    assert evaluate_case(generator, "", case, 1)["issues"] == [
        "wrong_schedule_time:07:00",
        "wrong_schedule_time_required:False",
    ]


def test_prompt_evaluation_reports_what_was_suggested():
    walk = SimpleNamespace(
        type="record_mood",
        exact_task="Log mood twice a day",
        source_ids=["S10"],
        source_excerpt=CASE["turns"][0]["text"],
        suggested_schedule=SuggestedSchedule(
            date="2026-11-26", time="19:15", time_zone=None, duration_days=None
        ),
    )
    generator = SimpleNamespace(generate=lambda *_: SimpleNamespace(action_candidates=[walk]))
    [action] = evaluate_case(generator, "", CASE, 1)["actions"]
    assert action["task"] == "Log mood twice a day"
    assert (action["schedule"]["date"], action["schedule"]["time"]) == ("2026-11-26", "19:15")


def test_raw_prompt_evaluation_checks_todo_title_meaning_and_length():
    case = {
        "name": "draft_repair_note",
        "turns": [{"role": "client", "text": "I'll draft a note about the repair."}],
        "expected_types": ["todo"],
        "expected_todo_title_terms": [["draft", "write"], ["repair", "note"]],
    }
    todo = SimpleNamespace(
        type="todo",
        title="Write repair note",
        source_ids=["S10"],
        source_excerpt=case["turns"][0]["text"],
    )
    generator = SimpleNamespace(generate=lambda *_: SimpleNamespace(action_candidates=[todo]))
    assert evaluate_case(generator, "", case, 1)["passed"]
    todo.title = "Send repair note"
    assert evaluate_case(generator, "", case, 1)["issues"] == ["wrong_todo_title_meaning"]
    todo.title = "Write a long note about the repair"
    assert evaluate_case(generator, "", case, 1)["issues"] == ["invalid_todo_title_length"]


def test_complete_prompt_examples_match_the_actual_candidate_schemas():
    import json
    from pathlib import Path

    from pydantic import TypeAdapter

    from app.schemas.session_insights import (
        EnjoyableActivityCandidate,
        PracticeCandidate,
        RecordMoodCandidate,
    )

    prompt = (
        Path(__file__).resolve().parents[1] / "app/prompts/session_insights_v0_6.txt"
    ).read_text()
    candidates = TypeAdapter(
        list[RecordMoodCandidate | EnjoyableActivityCandidate | PracticeCandidate]
    )
    for label, expected in (
        ("Mood-recording agreement only:", "record_mood"),
        ("Breathing-practice agreement only:", "practise_relaxation_breathing"),
        ("Enjoyable-activity agreement only:", "do_enjoyable_or_meaningful_activity"),
    ):
        example, _ = json.JSONDecoder().raw_decode(prompt.split(label, 1)[1].lstrip())
        parsed = candidates.validate_python(example)
        assert len(parsed) == 1
        assert parsed[0].type == expected
