"""The live Wave benchmark, run here with scripted replies. No model is called."""

import json
from datetime import date
from types import SimpleNamespace

import pytest
from httpx2 import HTTPError

from app.schemas.action_schedule import WEEKDAYS
from app.schemas.actions import MoodCandidateReviewRequest
from app.schemas.wave import WaveDecision
from app.services.wave_agent import RECALLED
from scripts import evaluate_wave
from scripts.evaluate_wave import CallLimitError, Meter, cost, run_chats, turn_issues
from tests.wave_chat_fixture import fictional_actions, maya_actions, wave_provider

# These checks use an agreed walk and an agreed note.
pytestmark = pytest.mark.usefixtures("walk_session")
USAGE = SimpleNamespace(
    input_tokens=3000,
    output_tokens=100,
    input_tokens_details=SimpleNamespace(cached_tokens=1000, cache_write_tokens=1500),
    output_tokens_details=SimpleNamespace(reasoning_tokens=0),
)


# What the real model searched for in the second live run, where it missed the right note.
LIVE_WORDS = ["sleep", "asleep", "falling", "bedtime", "insomnia"]


def scripted(limit=25, **changes):
    provider = wave_provider()
    parse = provider.responses.parse

    def respond(**kwargs):
        for words, decision in changes.get("replies", {}).items():
            if kwargs["text_format"] is WaveDecision and words in kwargs["input"][1]["content"]:
                return SimpleNamespace(output_parsed=decision, usage=USAGE, model="scripted")
        response = parse(**kwargs)
        return SimpleNamespace(output_parsed=response.output_parsed, usage=USAGE, model="scripted")

    provider.responses.parse = respond
    return Meter(provider, limit)


def maya_plan():
    items = fictional_actions() | maya_actions()
    kinds = ("mood_energy", "activity", "request", "practice")
    return [json.loads(items[kind].model_dump_json()) for kind in kinds]


def bench(meter, folder, *names):
    """Run the named chats, or all of them, on Maya's plan."""
    chosen = [chat for chat in evaluate_wave.CHATS if not names or chat["name"] in names]
    with evaluate_wave.local_site(meter, folder) as client:
        evaluate_wave.open_workspace(client)
        actions = maya_plan()
        evaluate_wave.load_plan(client, actions)
        return run_chats(client, actions, evaluate_wave.metered_calls(meter), chosen)


def test_the_benchmark_passes_when_wave_does_what_the_brief_asks(tmp_path):
    turns = bench(scripted(), tmp_path, "note", "work_request", "mood_and_walk")
    assert [turn["issues"] for turn in turns] == [[]] * 9
    first = next(turn for turn in turns if turn["input"].startswith("Mood was 5"))
    assert first["calls"] == 2 and first["input_tokens"] == 6000 and first["cached_tokens"] == 2000
    assert first["cache_write_tokens"] == 3000
    assert first["seconds"] >= 0 and first["reasoning_tokens"] == 0


def test_an_approved_plan_can_be_copied_to_another_workspace(tmp_path):
    with evaluate_wave.local_site(scripted(), tmp_path) as client:
        evaluate_wave.open_workspace(client)
        plan = evaluate_wave.approve_plan(client, evaluate_wave.summarize_session(client))
        types = {action["type"] for action in plan}
        assert types == {"record_mood", "do_enjoyable_or_meaningful_activity", "todo"}
        evaluate_wave.open_workspace(client)
        url = "/api/actions?include_todos=true"
        assert client.get(url).json()["actions"] == []
        evaluate_wave.load_plan(client, plan)
        assert client.get(url).json()["actions"] == plan


def test_the_shared_plan_still_loads_and_allows_a_check_in_today(tmp_path):
    actions = evaluate_wave.dated_today(json.loads(evaluate_wave.PLAN.read_text()), date.today())
    assert {action["type"] for action in actions} == set(evaluate_wave.SETTINGS)
    mood = next(action["settings"] for action in actions if action["type"] == "record_mood")
    assert mood["what_to_record"] == ["mood", "energy"]
    assert mood["start_date"] <= date.today().isoformat() <= mood["end_date"]
    with evaluate_wave.local_site(scripted(), tmp_path) as client:
        evaluate_wave.open_workspace(client)
        evaluate_wave.load_plan(client, actions)
        saved = client.get("/api/actions?include_todos=true").json()["actions"]
    assert {action["id"] for action in saved} == {action["id"] for action in actions}


def test_a_check_in_is_approved_for_its_whole_agreed_period():
    scale = {"id": "overall-day-mood-0-10-v1", "construct": "overall_day_mood", "version": "1"}
    scale |= {"minimum": 0, "maximum": 10, "minimum_label": "worst", "maximum_label": "best"}
    candidate = {
        "type": "record_mood",
        "what_to_record": ["mood", "energy"],
        "exact_task": "Record my mood and energy for the whole day",
        "frequency": "every evening",
        "timing": "around nine at night",
        "reference_period": "whole day",
        "start_date": "2026-12-24",
        "end_date": "2027-01-06",
        "configuration": {
            "input_kind": "numeric_0_10",
            "scale": scale | {"direction": "low_to_high"},
        },
        "suggested_schedule": {
            "date": "2026-12-24",
            "time_required": True,
            "time": "21:00",
            "time_zone": "Asia/Dubai",
            "days": list(WEEKDAYS),
            "duration_days": 14,
        },
    }
    keys = {"draft_id": "D", "source_version": "V"}
    review = MoodCandidateReviewRequest(**keys, **evaluate_wave.review_of(candidate))
    assert review.settings.what_to_record == ["mood", "energy"]
    assert review.settings.end_date is None
    assert review.schedule.repeat == "daily" and review.schedule.alert == "off"
    assert review.schedule.end_date == date(2027, 1, 6)


def test_the_benchmark_reports_a_planner_that_misses_the_action(tmp_path):
    missed = WaveDecision(choice="reply_wave", reply_kind="out_of_scope")
    turns = bench(scripted(replies={"I did write": missed}), tmp_path, "work_request")
    assert "no draft" in turns[0]["issues"]
    assert turns[1]["skipped"] and turns[1]["issues"]


def test_the_call_limit_stops_the_run_before_the_next_call(tmp_path):
    meter = scripted(limit=3)
    with pytest.raises(CallLimitError) as stopped:
        bench(meter, tmp_path, "note", "work_request")
    assert len(meter.calls) == 3
    assert [turn["chat"] for turn in stopped.value.turns] == ["note"] * 3


def test_a_provider_error_stops_the_run_without_repeating_its_text(tmp_path):
    def fail(**_):
        raise RuntimeError("Incorrect API key provided: sk-secret")

    meter = Meter(SimpleNamespace(responses=SimpleNamespace(parse=fail)), 25)
    with pytest.raises(evaluate_wave.ProviderFailedError) as stopped:
        bench(meter, tmp_path)
    assert "sk-secret" not in str(stopped.value) + json.dumps(meter.calls)
    assert meter.calls[0]["error"] == "RuntimeError"


def test_a_deployed_site_gets_the_fewest_calls_its_replies_can_mean():
    used = []
    count = evaluate_wave.inferred_calls(used, 6)
    plain = {"offer": None, "receipt": None, "waiting": False}
    assert len(count({"say": "Hello"}, plain)) == 1
    assert len(count({"say": "I walked"}, plain | {"receipt": {"kind": "activity"}})) == 3
    assert count({"tap": "accept"}, plain | {"receipt": {"kind": "mood"}}) == []
    assert len(used) == 4
    with pytest.raises(CallLimitError):
        count({"say": "Which one?"}, plain | {"waiting": True})


def test_a_saved_plan_is_as_fresh_on_the_day_it_is_used():
    plan = {
        "approved_on": "2026-12-26",
        "actions": [{"created_at": "2026-12-26T08:00:00Z", "schedule": {"date": "2026-12-27"}}],
    }
    assert evaluate_wave.dated_today(plan, date(2027, 1, 2)) == [
        {"created_at": "2027-01-02T08:00:00Z", "schedule": {"date": "2027-01-03"}}
    ]


def test_a_save_before_the_person_agreed_is_an_issue():
    seen = {"saved": {"activity": 1}, "draft": None, "offer": None, "message": "Logged."}
    assert "saved activity 1, expected 0" in turn_issues({"saved": {}}, seen)


def test_cost_counts_each_kind_of_input_once_at_its_own_price():
    million = {"input_tokens": 1_000_000, "cached_tokens": 0, "cache_write_tokens": 0}
    million |= {"output_tokens": 0}
    assert cost("gpt-6-luna", **million) == pytest.approx(0.10)
    assert cost("gpt-6-luna", **million | {"cached_tokens": 1_000_000}) == pytest.approx(0.01)
    assert cost("gpt-6-luna", **million | {"cache_write_tokens": 1_000_000}) == pytest.approx(0.125)
    # Cached and written tokens are already part of the input count.
    mixed = million | {"cached_tokens": 200_000, "cache_write_tokens": 300_000}
    assert cost("gpt-6-luna", **mixed) == pytest.approx(0.5 * 0.10 + 0.2 * 0.01 + 0.3 * 0.125)
    assert cost("gpt-6-luna", **million | {"output_tokens": 1_000_000}) == pytest.approx(0.60)
    assert cost("gpt-6.2-sol", **million | {"output_tokens": 1_000_000}) == pytest.approx(12.0)


def test_a_report_from_before_cache_writes_were_counted_can_still_be_compared(tmp_path):
    turns = bench(scripted(), tmp_path, "note")
    report = {"label": "New", "turns": turns}
    old = json.loads((evaluate_wave.PLAN.parent / "main-2fde2ac.json").read_text())
    assert evaluate_wave.summary(old["turns"])["cache_write_tokens"] is None
    assert evaluate_wave.summary(old["turns"])["usd"] == old["summary"]["usd"]
    assert "| cache_write_tokens | None | 3000 |" in evaluate_wave.markdown(old, report)


def test_a_failed_turn_stops_the_run_and_is_kept_in_the_report(tmp_path):
    # The model can answer without a decision, for example when it refuses.
    with pytest.raises(evaluate_wave.TurnFailedError) as stopped:
        bench(scripted(replies={"I did write": None}), tmp_path, "note", "work_request")
    turns = stopped.value.turns
    assert [turn["chat"] for turn in turns] == ["note", "note", "note", "work_request"]
    assert turns[-1]["issues"] == ["no draft", "turn failed"] and turns[-1]["calls"]


def test_what_is_saved_is_read_back_and_a_failed_read_is_not_taken_as_nothing(tmp_path):
    save_note = {
        "name": "saved_note",
        "turns": [
            {"say": "I just had a fight with my boyfriend.", "expect": {"offer": "note_consent"}},
            {"tap": "accept", "expect": {"draft": evaluate_wave.NOTE}},
            {"tap": "accept", "expect": {"saved": {"note": 1}}},
        ],
    }
    meter = scripted()
    with evaluate_wave.local_site(meter, tmp_path) as client:
        evaluate_wave.open_workspace(client)
        actions = maya_plan()
        evaluate_wave.load_plan(client, actions)
        turns = run_chats(client, actions, evaluate_wave.metered_calls(meter), [save_note])
        assert [turn["issues"] for turn in turns] == [[], [], []]
        client.headers["X-Moodi-Workspace"] = "not-this-workspace"
        with pytest.raises(HTTPError):
            evaluate_wave.read_saved(client, actions)


def test_the_memory_chats_pass_when_wave_shows_the_records_that_answer(tmp_path):
    search = WaveDecision(choice="read_wave_memory", memory={"words": LIVE_WORDS})
    meter = scripted(replies={"bring back": search})
    parse = meter.client.responses.parse

    def respond(**kwargs):
        facts = json.loads(kwargs["input"][1]["content"])
        if "memory" in facts["observations"]:
            # Choose as a careful planner would: only what the question is about.
            wanted = {"omar": "nervous", "work-request": "work-request", "agree": "extra work"}
            word = next((w for k, w in wanted.items() if k in facts["message"].casefold()), "")
            found = facts["observations"]["memory"]["found"]
            picks = [item["index"] for item in found if word in item["text"].casefold()]
            decision = WaveDecision(choice="show_wave_memory", matches=picks)
            return SimpleNamespace(output_parsed=decision, usage=USAGE, model="scripted")
        return parse(**kwargs)

    meter.client.responses.parse = respond
    with evaluate_wave.local_site(meter, tmp_path) as client:
        turns = evaluate_wave.run_memory_chats(client, evaluate_wave.metered_calls(meter))
    assert {turn["chat"]: turn["issues"] for turn in turns} == {
        chat["name"]: [] for chat in evaluate_wave.MEMORY_CHATS
    }
    assert sum(turn["calls"] for turn in turns) == len(turns) + 1


def test_a_benchmark_chat_sends_the_same_history_as_the_app(tmp_path):
    chat = {
        "name": "recall_then_talk",
        "turns": [
            {"say": "What did I say about Omar?", "expect": {"shows": ["nervous"]}},
            {"say": "Hello", "expect": {"asks": False}},
        ],
    }
    meter, sent = scripted(), []
    with evaluate_wave.local_site(meter, tmp_path) as client:
        post = client.post

        def record(url, **kwargs):
            if url.startswith("/api/wave/"):
                sent.append(kwargs["json"]["history"])
            return post(url, **kwargs)

        client.post = record
        evaluate_wave.run_memory_chats(client, evaluate_wave.metered_calls(meter), [chat])
    assert sent[1][1] == {"role": "assistant", "text": RECALLED}


def test_a_reply_with_the_wrong_record_or_date_is_an_issue():
    seen = {"saved": {}, "draft": None, "offer": None, "waiting": False, "message": "Omar, today"}
    expect = {"shows": ["omar", "nervous"], "hides": ["today"], "days_ago": [10]}
    assert len(turn_issues(expect, seen)) == 3


def test_a_cache_key_keeps_two_versions_from_sharing_a_cache(tmp_path):
    sent = []

    def metered(**options):
        provider = wave_provider()
        parse = provider.responses.parse

        def respond(**kwargs):
            sent.append(kwargs)
            response = parse(**kwargs)
            parsed = response.output_parsed
            return SimpleNamespace(output_parsed=parsed, usage=USAGE, model="scripted")

        provider.responses.parse = respond
        return Meter(provider, 25, **options)

    keyed = metered(cache_key="fictional-benchmark-a")
    bench(keyed, tmp_path, "crisis")
    assert {request.get("prompt_cache_key") for request in sent} == {"fictional-benchmark-a"}
    assert {(call["cache_mode"], call["store"]) for call in keyed.calls} == {("explicit", False)}

    sent.clear()
    bench(metered(), tmp_path, "crisis")
    assert sent and all("prompt_cache_key" not in request for request in sent)
