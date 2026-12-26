"""The sleep question from the live runs, replayed offline: which records it finds, which one is
shown and what happens when none fits. A script stands in for the model, so this does not show what
the model itself would choose."""

# ruff: noqa: F401, F811 - fixtures are imported by name

import json
from types import SimpleNamespace

import pytest

from app.schemas.wave import WaveDecision
from app.services.wave_memory import CLOSEST, FOUND, GONE, NO_MORE, NOT_FOUND
from scripts import evaluate_wave
from tests.test_agent import guest
from tests.test_wave_agent import answer
from tests.test_wave_memory import asked, found, records
from tests.test_wave_offers import Chat, planner

SLEEP = next(chat for chat in evaluate_wave.MEMORY_CHATS if chat["name"] == "recall_by_meaning")
QUESTION = SLEEP["turns"][0]["say"]
RIGHT, WRONG = "drowsy", "breathing"


def live_searches():
    """Every search the real model made for this question, from the saved reports."""
    searches = []
    for name in ("records-eaf141a", "records-0a4f296"):
        report = json.loads((evaluate_wave.PLAN.parent / f"{name}.json").read_text())
        calls = iter(report["calls"])
        for turn in report["turns"]:
            made = [next(calls)["decision"] for _ in range(turn["calls"])]
            if turn["chat"] == SLEEP["name"]:
                searches += [item["memory"] for item in made if item["choice"].startswith("read")]
    return searches


def test_the_reports_still_hold_the_live_searches():
    assert len(live_searches()) == 4
    assert any("breathing" in search["words"] for search in live_searches())


def sleep_chat(folder, search, choose):
    """Ask the live question on the live plan and records. `choose` picks from what was found."""
    seen = []

    def respond(**kwargs):
        facts = json.loads(kwargs["input"][1]["content"])
        if "memory" in facts["observations"]:
            seen.append([item["text"] for item in facts["observations"]["memory"]["found"]])
            decision = choose(seen[-1])
        else:
            decision = WaveDecision(choice="read_wave_memory", memory=search)
        return SimpleNamespace(output_parsed=decision)

    client = SimpleNamespace(responses=SimpleNamespace(parse=respond))
    with evaluate_wave.local_site(client, folder) as site:
        (turn,) = evaluate_wave.run_memory_chats(site, lambda *_: [], [SLEEP])
    return turn, seen


def picks(word):
    def choose(texts):
        matches = [index for index, text in enumerate(texts) if word in text.casefold()]
        return WaveDecision(choice="show_wave_memory", matches=matches)

    return choose


@pytest.mark.parametrize("search", live_searches(), ids=lambda search: "+".join(search["words"]))
def test_every_live_search_offers_the_right_note_and_shows_only_that(tmp_path, search):
    turn, seen = sleep_chat(tmp_path, search, picks(RIGHT))
    assert sum(RIGHT in text for text in seen[0]) == 1
    assert turn["issues"] == [] and WRONG not in turn["seen"]["message"].casefold()
    # The note never says “sleep”, so Wave does not claim that it is the answer.
    assert turn["seen"]["message"].startswith(CLOSEST)


def test_a_wrong_pick_is_never_presented_as_the_answer(tmp_path):
    # What went wrong live: “breathing” was the model's word, and it matched the practice exactly.
    search = next(item for item in live_searches() if "breathing" in item["words"])
    turn, seen = sleep_chat(tmp_path, search, picks(WRONG))
    assert any(WRONG in text.casefold() for text in seen[0])
    assert turn["issues"] and turn["seen"]["message"].startswith(CLOSEST)


def test_model_text_cannot_stand_in_for_a_record_it_did_not_pick(tmp_path):
    invented = WaveDecision(
        choice="reply_wave", question="The breathing practice helped you sleep."
    )
    for number, search in enumerate(live_searches()):
        turn, _ = sleep_chat(tmp_path / str(number), search, lambda _: invented)
        assert turn["seen"]["message"] == NOT_FOUND


# --- The rest of that chat, as it went in the final live check -----------------------------------

LIVE = json.loads((evaluate_wave.PLAN.parent / "live-ee6b53d.json").read_text())["turns"]
EDITED = "Reading a paperback in the hallway made me sleepy after an hour awake."


@pytest.fixture
def live_chat(tmp_path):
    """The live chat on the live plan and records. The model answers only with `replies`."""
    replies, calls = [], []

    def respond(**kwargs):
        calls.append(json.loads(kwargs["input"][1]["content"]))
        return SimpleNamespace(output_parsed=WaveDecision.model_validate(replies.pop(0)))

    client = SimpleNamespace(responses=SimpleNamespace(parse=respond))
    with evaluate_wave.local_site(client, tmp_path) as site:
        past = json.loads(evaluate_wave.PAST.read_text())
        plan = json.loads(evaluate_wave.PLAN.read_text())
        agreed = evaluate_wave.days_before(past["plan_days_ago"])
        actions = evaluate_wave.dated_today(plan, agreed)
        evaluate_wave.open_workspace(site)
        evaluate_wave.load_plan(site, actions)
        evaluate_wave.load_past(site, actions, past)
        notes, chat = "/api/journey-notes", Chat(site)
        note = next(n for n in site.get(notes).json()["notes"] if RIGHT in n["text"])

        def say(message, *decisions, **extra):
            replies[:], calls[:] = decisions, []
            return chat.say(message, **extra), list(calls)

        def edit():
            body = {"text": EDITED, "expected_revision": note["revision"]}
            assert site.put(f"{notes}/{note['id']}", json=body).status_code == 200

        def delete():
            assert site.delete(f"{notes}/{note['id']}").status_code == 204

        yield SimpleNamespace(say=say, edit=edit, delete=delete, source=f"note:{note['id']}")


def turn_from(live):
    decisions = [call["decision"] for call in live["calls"]]
    return live["input"], decisions, {"history": live["sent_history"]}


def test_the_live_chat_with_the_models_own_decisions_now_ends_well(live_chat):
    """The model's last two decisions were a search for “breathing” and “tea”, and a wrong pick."""
    sleep, edited, deleted = LIVE
    assert deleted["issues"] and "breathing" in deleted["calls"][0]["decision"]["memory"]["words"]

    message, decisions, extra = turn_from(sleep)
    reply, calls = live_chat.say(message, *decisions, **extra)
    assert len(calls) == 2 and reply["sources"] == [live_chat.source]
    live_chat.edit()
    message, decisions, extra = turn_from(edited)
    reply, calls = live_chat.say(message, *decisions, **extra)
    assert calls == [] and reply["sources"] == [live_chat.source]
    assert EDITED.rstrip(".") in reply["message"] and RIGHT not in reply["message"]
    live_chat.delete()
    message, decisions, extra = turn_from(deleted)
    reply, calls = live_chat.say(message, *decisions, **extra)
    assert calls == [] and reply["message"] == GONE
    assert "sources" not in reply and "recalled" not in reply


@pytest.mark.parametrize("message", ["Can you show me that again?", "What else?"])
def test_the_model_cannot_answer_for_the_deleted_note_in_its_own_words(live_chat, message):
    asking, decisions, extra = turn_from(LIVE[0])
    live_chat.say(asking, *decisions, **extra)
    live_chat.delete()
    invented = {"choice": "reply_wave", "question": "Reading helped you sleep."}
    history = LIVE[1]["sent_history"]
    reply, calls = live_chat.say(message, invented, history=history)
    assert calls == [] and reply["message"] == (GONE if "again" in message else NO_MORE)


def test_asking_the_sleep_question_does_not_count_as_telling_wave_about_it(live_chat):
    asking, decisions, extra = turn_from(LIVE[0])
    live_chat.say(asking, *decisions, **extra)
    live_chat.delete()
    invented = {"choice": "reply_wave", "question": "You said reading helped you sleep."}
    history = LIVE[1]["sent_history"]
    reply, _ = live_chat.say("What did I write about my sleep?", invented, history=history)
    assert reply["message"] == NOT_FOUND


# --- Records that only look as if they fit -------------------------------------------------------

DECOYS = (
    "I am tired of arguing with my manager",
    "We planted a flower bed",
    "The wake for my uncle was on Sunday",
)


def test_records_that_share_only_a_related_word_can_all_be_turned_down(records):
    for text in DECOYS:
        records.note(text)
    question = "What did I write about my insomnia?"
    reply, calls, _ = asked(records, question, answer("show_wave_memory"))
    assert len(found(calls[0])) == len(DECOYS) and reply["message"] == NOT_FOUND
    guess = answer("reply_wave", question="Planting a flower bed helped.")
    reply, _, _ = asked(records, question, guess)
    assert reply["message"] == NOT_FOUND


def test_the_right_record_comes_before_the_ones_that_only_look_right(records):
    records.note("Reading made me sleepy after lying awake in bed", days=20)
    for text in DECOYS:
        records.note(text, days=1)
    _, calls, _ = asked(records, "What did I write about insomnia?", answer("show_wave_memory"))
    assert found(calls[0])[0]["text"].startswith("Reading made me sleepy")


def test_a_word_that_was_found_brings_no_related_ones_with_it(records):
    records.note("I slept badly", days=9)
    for text in DECOYS:
        records.note(text, days=1)
    question = "What did I write about my sleep and insomnia?"
    reply, calls, _ = asked(records, question, answer("show_wave_memory", matches=[0]))
    assert [item["text"] for item in found(calls[0])] == ["I slept badly"]
    assert reply["message"].startswith(FOUND)


def test_a_word_nobody_wrote_is_looked_up_by_meaning_beside_one_that_was(records):
    records.note("Omar called", days=2)
    records.note("I lay awake for an hour", days=6)
    question = "Did I tell Omar about my insomnia?"
    _, calls, _ = asked(records, question, answer("show_wave_memory", matches=[0]))
    # What they named comes first, and only that can be shown without the planner's choice.
    assert [item["text"] for item in found(calls[0])] == ["Omar called", "I lay awake for an hour"]
    vague = answer("reply_wave", question="I think so.")
    reply, _, _ = asked(records, question, vague)
    assert "Omar called" in reply["message"] and "awake" not in reply["message"]


def test_how_well_a_word_like_helped_matches_says_nothing(records):
    records.note("My aunt helped me move")
    _, calls, _ = asked(records, "What did I say helped with sleep?", answer("show_wave_memory"))
    assert found(calls[0]) == []
