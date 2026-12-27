import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from app.schemas.mood_preparation import (
    GeneratedMoodOpening,
    GeneratedMoodReflection,
    GeneratedMoodSummary,
    MoodReflectionReply,
)
from app.services.mood_preparation import DATE_TOKEN, SUPPORT_MESSAGES, spoken_date
from tests.test_actions import generate_candidate
from tests.test_mood_preparation import MoodClient, open_today
from tests.test_mood_setup import setup_request
from tests.test_session_insights import configured_client

PROMPTS = Path(__file__).resolve().parents[1] / "app" / "prompts"


class ReflectionClient(MoodClient):
    def __init__(self):
        super().__init__()
        self.reflection_calls = []
        self.summary_inputs = []
        self.summary = {"text": "Going outside after the calls helped you feel more at ease."}
        self.context = []
        self.waiting = Event()
        self.release_reflection = None
        self.reply_kind = None
        self.turns = None
        # Scripted conversations by their first answer, each with its summary. See rehearse().
        self.conversations = {}
        self.support = None
        self.first_question = None
        self.follow_up_excerpt = None
        self.follow_up_question = None
        self.follow_up_reason = "Find out how the new detail affected the rest of the day."
        self.fail_once = False
        self.invalid_json_once = False
        original = self.responses.parse

        def parse(**kwargs):
            if kwargs["text_format"] is GeneratedMoodSummary:
                self.summary_inputs.append(json.loads(kwargs["input"][1]["content"]))
                summary = self.summary
                if scripted_one := self.conversation(self.summary_inputs[-1]):
                    summary = {"text": scripted_one[1]}
                return SimpleNamespace(output_parsed=GeneratedMoodSummary(**summary))
            if kwargs["text_format"] is not GeneratedMoodReflection:
                return original(**kwargs)
            self.reflection_calls.append(kwargs)
            context = json.loads(kwargs["input"][1]["content"])
            self.context.append(context)
            self.waiting.set()
            if self.release_reflection is not None:
                assert self.release_reflection.wait(5)
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("PRIVATE_PROVIDER_MESSAGE")
            if self.invalid_json_once:
                self.invalid_json_once = False
                return GeneratedMoodReflection.model_validate_json("{} trailing control token")
            current = context["current_entry"]
            answers = current["data"]["reflection_answers"]
            count = len(answers)
            if self.support:
                return SimpleNamespace(
                    output_parsed=GeneratedMoodReflection(
                        kind="finish", text=None, source_ids=[], support=self.support
                    )
                )
            turns = self.turns
            if turns is None and (scripted_one := self.conversation(current["data"])):
                turns = scripted_one[0]
            if turns is not None:
                turn = turns[count]
                return SimpleNamespace(
                    output_parsed=GeneratedMoodReflection(
                        kind="question" if turn else "finish",
                        source_ids=[current["id"]] if turn else [],
                        **turn or {"text": None},
                    )
                )
            kind = self.reply_kind or ("finish" if count == 2 else "question")
            text = {
                "finish": None,
                "question": (
                    self.first_question or "What do you think shaped your mood today?"
                    if not count
                    else self.follow_up_question
                    or {
                        1: "How did it feel when you came back inside?",
                        2: "What stood out about that moment?",
                        3: "What made it easier to pause?",
                        4: "What would you like to remember from that?",
                    }.get(count, "Was there anything else?")
                ),
            }[kind]
            excerpt = None
            if count and kind == "question":
                excerpt = answers[-1]["answer"][:160]
                if self.follow_up_excerpt is not None:
                    excerpt = self.follow_up_excerpt or None
            reply = GeneratedMoodReflection(
                kind=kind,
                text=text,
                source_ids=[current["id"]] if text else [],
                answer_excerpt=excerpt,
                follow_up_reason=self.follow_up_reason if count and kind == "question" else None,
            )
            return SimpleNamespace(output_parsed=reply, _request_id="reflection-request-id")

        self.responses.parse = parse

    def conversation(self, data):
        answers = data.get("reflection_answers")
        return self.conversations.get(answers[0]["answer"]) if answers else None

    def rehearse(self, name, summary):
        """Hold this conversation with anyone who opens with its first answer."""
        _, answers, questions = CONVERSATIONS[name]
        self.conversations[answers[0][0]] = (scripted(answers, questions), summary)


def setup(client):
    recording, insights = generate_candidate(client)
    request = setup_request(insights, ["mood", "energy", "sleep_quality", "motivation"])
    result = client.put(f"/recordings/{recording['id']}/action-candidates/C1/review", json=request)
    assert result.status_code == 200
    return result.json()["action"]


def open_adaptive(client, action):
    base = f"/actions/{action['id']}/entries"
    opened = client.post(f"{base}/today", json={"time_zone": "Europe/Belgrade", "adaptive": True})
    assert opened.status_code == 200
    entry = opened.json()
    return f"{base}/{entry['id']}", entry


def save(client, path, entry, **changes):
    response = client.put(
        f"{path}/draft",
        json={
            "values": entry["values"] | changes,
            "expected_revision": entry["revision"],
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def ratings(client, path, entry, action):
    return save(
        client,
        path,
        entry,
        mood_value=4,
        energy_value=0,
        sleep_quality_value=7,
        motivation_value=None,
        scale_id=action["settings"]["configuration"]["scale"]["id"],
        current_step="reflection",
    )


def reflect(client, path, entry, retry=False):
    response = client.post(
        f"{path}/reflect", json={"expected_revision": entry["revision"], "retry": retry}
    )
    assert response.status_code == 200, response.text
    return response.json()


def answer(client, path, entry, text):
    reflection = entry["ai_reflection"]
    return save(
        client,
        path,
        entry,
        reflection_answers=[
            *entry["values"]["reflection_answers"],
            {
                "question_id": reflection["generation_id"],
                "question": reflection["reply"]["text"],
                "answer": text,
            },
        ],
    )


@pytest.mark.parametrize(
    ("mood", "energy", "sleep", "motivation", "question"),
    [
        (8, None, None, None, "Sounds like the day felt good. Want to share anything that helped?"),
        (
            2,
            None,
            None,
            None,
            "Sounds like it may have been a hard day. Want to share anything that stood out?",
        ),
        (
            7,
            2,
            None,
            8,
            "Your ratings sound mixed. Is there anything about that you’d like to share?",
        ),
    ],
)
def test_first_reflection_receives_saved_ratings_and_uses_current_instructions(
    recordings_dir, mood, energy, sleep, motivation, question
):
    fake = ReflectionClient()
    fake.first_question = question
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        opening = client.post(f"{path}/prepare").json()["ai_preparation"]
        assert opening["prompt_version"] == "v5"
        opening_prompt = fake.opening_calls[0]["input"][0]["content"]
        assert "How do you\nfeel today?" in opening_prompt
        assert "How did you feel that day?" in opening_prompt
        saved = save(
            client,
            path,
            entry,
            mood_value=mood,
            energy_value=energy,
            sleep_quality_value=sleep,
            motivation_value=motivation,
            scale_id=action["settings"]["configuration"]["scale"]["id"],
            current_step="reflection",
        )
        response = reflect(client, path, saved)
        reply = response["ai_reflection"]["reply"]
        assert reply["text"] == question
        assert reply["kind"] == "question"
        assert response["status"] == "draft"
        assert len(fake.reflection_calls) == 1
        assert fake.reflection_calls[0]["reasoning"] == {"effort": "low"}
        assert fake.reflection_calls[0]["max_output_tokens"] == 1200
        prompt = fake.reflection_calls[0]["input"][0]["content"]
        assert "acknowledge what the person rated in current_entry.data" in prompt
        assert "If the\nratings are mixed" in prompt
        data = fake.context[0]["current_entry"]["data"]
        assert [
            data[key]
            for key in ("mood_value", "energy_value", "sleep_quality_value", "motivation_value")
        ] == [mood, energy, sleep, motivation]
        assert data["reflection_answers"] == []


def test_adaptive_opening_and_reflection_restore_through_follow_up_and_a_note_of_their_own(
    recordings_dir,
):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        assert entry["adaptive"] is True
        opening = client.post(f"{path}/prepare").json()["ai_preparation"]
        assert opening["prompt_version"] == "v5"
        assert opening["opening"]["questions"] == []
        saved = ratings(client, path, entry, action)
        first = reflect(client, path, saved)
        assert first["revision"] == saved["revision"]
        assert first["ai_reflection"]["reply"]["kind"] == "question"
        assert "shaped your mood" in first["ai_reflection"]["reply"]["text"]
        assert "{{date:" in first["ai_reflection"]["reply"]["text"]
        assert fake.context[0]["current_entry"]["data"]["energy_value"] == 0
        assert fake.context[0]["current_entry"]["data"]["motivation_value"] is None

    with configured_client(recordings_dir, fake) as client:
        _, reopened = open_adaptive(client, action)
        assert reopened == first
        assert reflect(client, path, reopened) == first
        assert len(fake.reflection_calls) == 1
        first_answer = (
            "I thought it was all the meetings, but they went fine once they started. "
            "I was exhausted before work even began. I stepped outside after the calls, "
            "and the light and quiet helped me feel a little more at ease."
        )
        fake.follow_up_excerpt = "the light and quiet helped me feel a little more at ease"
        answered = answer(client, path, first, first_answer)
        second = reflect(client, path, answered)
        sent = fake.context[1]["current_entry"]["data"]["reflection_answers"][0]
        assert sent == {
            "question_id": first["ai_reflection"]["generation_id"],
            "question": first["ai_reflection"]["reply"]["text"],
            "answer": first_answer,
        }
        assert second["ai_reflection"]["reply"]["kind"] == "question"
        assert "answer_excerpt" not in second["ai_reflection"]["reply"]
        assert "follow_up_reason" not in second["ai_reflection"]["reply"]
        answered = answer(client, path, second, "I felt a little more alert.")
        finished = reflect(client, path, answered)
        assert finished["ai_reflection"]["reply"]["kind"] == "finish"
        assert finished["values"]["session_note"] is None
        assert fake.context[2]["remaining_questions"] == 3
        confirm = client.post(
            f"{path}/confirm",
            json={
                "values": finished["values"]
                | {"session_note": "I felt a little more alert afterward."},
                "expected_revision": finished["revision"],
                "idempotency_key": "reflect-1",
            },
        ).json()
        assert confirm["status"] == "confirmed"
        assert [item["answer"] for item in confirm["values"]["reflection_answers"]] == [
            first_answer,
            "I felt a little more alert.",
        ]
        assert confirm["values"]["session_note"] == "I felt a little more alert afterward."
        assert all(
            call["model"] == "gpt-6-luna" and call["store"] is False
            for call in fake.reflection_calls
        )
        assert reflect(client, path, confirm) == confirm
        assert len(fake.reflection_calls) == 3


def test_review_summary_uses_all_submitted_answers_and_tracks_edits(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        one = answer(client, path, first, "The calls were exhausting.")
        second = reflect(client, path, one)
        two = answer(client, path, second, "It helped to get outside.")
        review = save(client, path, two, current_step="review")
        request = {"expected_revision": review["revision"]}

        response = client.post(f"{path}/summary", json=request)
        assert response.status_code == 200
        summarized = response.json()
        assert summarized["ai_summary"]["status"] == "ready"
        assert summarized["ai_summary"]["text"] == (
            "Going outside after the calls helped you feel more at ease."
        )
        assert summarized["revision"] == review["revision"]
        assert summarized["values"] == review["values"]
        assert summarized["ai_reflection"] == review["ai_reflection"]
        [content] = fake.summary_inputs
        assert list(content) == ["reflection_answers"]
        assert content["reflection_answers"] == [
            {"question": DATE_TOKEN.sub(spoken_date, item["question"]), "answer": item["answer"]}
            for item in two["values"]["reflection_answers"]
        ]
        assert client.post(f"{path}/summary", json=request).json() == summarized
        assert len(fake.summary_inputs) == 1

        marked = save(client, path, summarized, session_note="Bring this up next time.")
        assert marked["ai_summary"] == summarized["ai_summary"]
        edited = save(client, path, marked, context="Other things also helped.")
        assert edited["ai_summary"] is None
        regenerated = client.post(
            f"{path}/summary", json={"expected_revision": edited["revision"]}
        ).json()
        assert regenerated["ai_summary"]["status"] == "ready"
        assert fake.summary_inputs[-1]["context"] == "Other things also helped."
        confirmed = client.post(
            f"{path}/confirm",
            json={
                "expected_revision": regenerated["revision"],
                "values": regenerated["values"],
                "idempotency_key": "summary-review",
            },
        ).json()
        assert confirmed["status"] == "confirmed"
        assert confirmed["ai_summary"] == regenerated["ai_summary"]


def test_ratings_only_review_does_not_call_summary_model(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        review = save(client, path, ratings(client, path, entry, action), current_step="review")
        response = client.post(f"{path}/summary", json={"expected_revision": review["revision"]})
        assert response.status_code == 200
        assert response.json()["ai_summary"] is None
        assert fake.summary_inputs == []


def test_saved_entry_can_generate_a_missing_summary_without_changing_the_entry(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "It helped to get outside.")
        confirmed = client.post(
            f"{path}/confirm",
            json={
                "expected_revision": answered["revision"],
                "values": answered["values"],
                "idempotency_key": "confirm-before-summary",
            },
        ).json()
        assert confirmed["status"] == "confirmed"
        assert confirmed["ai_summary"] is None

        request = {"expected_revision": confirmed["revision"]}
        response = client.post(f"{path}/summary", json=request)
        assert response.status_code == 200
        summarized = response.json()
        assert summarized["ai_summary"]["status"] == "ready"
        assert summarized == confirmed | {"ai_summary": summarized["ai_summary"]}
        assert client.post(f"{path}/summary", json=request).json() == summarized
        assert len(fake.summary_inputs) == 1

    with configured_client(recordings_dir, fake) as client:
        assert client.post(f"{path}/summary", json=request).json() == summarized
    assert len(fake.summary_inputs) == 1


def test_pending_generation_joins_and_cannot_write_after_finish(recordings_dir):
    fake = ReflectionClient()
    fake.release_reflection = Event()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        saved = ratings(client, path, entry, action)
        with ThreadPoolExecutor() as workers:
            original = workers.submit(reflect, client, path, saved)
            try:
                assert fake.waiting.wait(3)
                duplicate = reflect(client, path, saved)
                assert duplicate["ai_reflection"]["status"] == "pending"
                _, reopened = open_adaptive(client, action)
                assert reopened == duplicate
                confirmed = client.post(
                    f"{path}/confirm",
                    json={
                        "values": saved["values"],
                        "expected_revision": saved["revision"],
                        "idempotency_key": "finish-while-waiting",
                    },
                ).json()
                assert confirmed["status"] == "confirmed"
                assert confirmed["ai_reflection"] is None
            finally:
                fake.release_reflection.set()
            assert original.result(timeout=5) == confirmed
        assert len(fake.reflection_calls) == 1


def test_reflection_failure_retry_and_edited_ratings_use_the_latest_values(recordings_dir):
    fake = ReflectionClient()
    fake.fail_once = True
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        saved = ratings(client, path, entry, action)
        unavailable = reflect(client, path, saved)
        assert unavailable["ai_reflection"]["status"] == "unavailable"
        assert reflect(client, path, saved) == unavailable
        first = reflect(client, path, saved, retry=True)
        assert first["ai_reflection"]["status"] == "ready"
        assert len(fake.reflection_calls) == 2
        edited = save(client, path, first, energy_value=8)
        assert edited["ai_reflection"] is None
        stale = client.post(f"{path}/reflect", json={"expected_revision": first["revision"]})
        assert stale.status_code == 409
        current = reflect(client, path, edited)
        assert fake.context[-1]["current_entry"]["data"]["energy_value"] == 8
        assert current["ai_reflection"]["generation_id"] != first["ai_reflection"]["generation_id"]


def test_legacy_draft_is_not_upgraded_in_place(recordings_dir):
    with configured_client(recordings_dir, ReflectionClient()) as client:
        action = setup(client)
        legacy = open_today(client, action["id"])
        path, reopened = open_adaptive(client, action)
        assert reopened == legacy
        response = client.post(f"{path}/reflect", json={"expected_revision": legacy["revision"]})
        assert response.status_code == 409


def test_edited_ratings_invalidate_a_pending_question(recordings_dir):
    fake = ReflectionClient()
    fake.release_reflection = Event()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        saved = ratings(client, path, entry, action)
        with ThreadPoolExecutor() as workers:
            original = workers.submit(reflect, client, path, saved)
            try:
                assert fake.waiting.wait(3)
                edited = save(client, path, saved, energy_value=6)
                assert edited["ai_reflection"] is None
            finally:
                fake.release_reflection.set()
            assert original.result(timeout=5) == edited
        fresh = reflect(client, path, edited)
        assert fresh["ai_reflection"]["status"] == "ready"
        assert fake.context[-1]["current_entry"]["data"]["energy_value"] == 6


@pytest.mark.parametrize(
    "generated",
    ["What stood out? Why?", "Why was your mood 4 out of 10?", "Why was your mood 4/10?"],
)
def test_invalid_first_question_has_no_scripted_replacement(recordings_dir, generated):
    fake = ReflectionClient()
    fake.first_question = generated
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        saved = ratings(client, path, entry, action)
        response = reflect(client, path, saved)
        assert response["ai_reflection"]["status"] == "unavailable"
        assert response["ai_reflection"]["reply"] is None
        assert reflect(client, path, response) == response
        assert len(fake.reflection_calls) == 2
        assert fake.context[1]["format_retry"] is True


def test_invalid_provider_format_is_retried_with_the_same_full_reply(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(
            client, path, first, "My work came to mind, but the meetings all went well."
        )
        fake.invalid_json_once = True
        result = reflect(client, path, answered)
        assert result["ai_reflection"]["reply"]["kind"] == "question"
        assert len(fake.reflection_calls) == 3
        assert fake.context[2] == fake.context[1] | {
            "format_retry": True,
            "validation_feedback": "Return one complete structured response, including support.",
        }
        assert fake.reflection_calls[2]["timeout"] == 15.0


@pytest.mark.parametrize(
    "text",
    [
        "Fine.",
        "I don’t know.",
        "It was alright.",
        "No thanks.",
        "Not now",
        "Skip",
        "I’d rather not say.",
        "I don't want to talk about it.",
    ],
)
def test_vague_reply_or_refusal_finishes_after_one_question_without_calling_model(
    recordings_dir, text
):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, text)
        closed = reflect(client, path, answered)
        assert closed["ai_reflection"]["status"] == "ready"
        assert closed["ai_reflection"]["reply"] == {
            "kind": "finish",
            "text": None,
            "source_ids": [],
        }
        assert closed["values"]["reflection_answers"] == answered["values"]["reflection_answers"]
        assert reflect(client, path, closed) == closed
        assert len(fake.reflection_calls) == 1


def test_short_specific_reply_can_get_one_focused_follow_up(recordings_dir):
    fake = ReflectionClient()
    fake.follow_up_excerpt = "barely slept"
    fake.follow_up_question = "What did you notice about your mood after so little sleep?"
    fake.follow_up_reason = "Find out whether the poor sleep affected the person's mood."
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "I barely slept.")
        followed = reflect(client, path, answered)
        assert followed["ai_reflection"]["reply"]["text"] == fake.follow_up_question
        assert followed["values"]["reflection_answers"] == answered["values"]["reflection_answers"]
        assert len(fake.reflection_calls) == 2


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Fighting with my girlfriend.", "question"),
        ("I fought with my girlfriend and felt on edge for the rest of the day.", "finish"),
        ("I fought with my girlfriend, but I don't want to talk about it.", "finish"),
    ],
)
def test_specific_event_follow_up_depends_on_whether_impact_is_known(
    recordings_dir, text, expected
):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        saved = answer(client, path, first, text)
        fake.reply_kind = expected
        fake.follow_up_question = "How were you feeling after the argument?"
        fake.follow_up_reason = "The person named the argument and left its impact open."
        reply = reflect(client, path, saved)
        assert reply["ai_reflection"]["status"] == "ready"
        assert reply["ai_reflection"]["reply"]["kind"] == expected
        assert fake.context[-1]["current_entry"]["data"]["reflection_answers"][-1]["answer"] == text
        assert len(fake.reflection_calls) == 2

        if expected == "question":
            assert f'"{text}"' in fake.reflection_calls[-1]["input"][0]["content"]
            assert reply["ai_reflection"]["reply"]["text"] == fake.follow_up_question
            ambiguous = answer(client, path, reply, "I don't know.")
            closed = reflect(client, path, ambiguous)
            assert closed["ai_reflection"]["reply"]["kind"] == "finish"
            assert len(fake.reflection_calls) == 2


def test_complete_reply_closes_without_writing_a_session_note(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(
            client, path, first, "Work felt overwhelming, but a walk helped me settle."
        )
        fake.reply_kind = "finish"
        closed = reflect(client, path, answered)
        assert closed["ai_reflection"]["reply"]["kind"] == "finish"
        assert closed["values"]["session_note"] is None
        assert len(fake.reflection_calls) == 2


def test_repeated_information_closes_even_when_the_model_tries_to_ask(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        one = answer(client, path, first, "A quiet walk helped after work.")
        second = reflect(client, path, one)
        assert second["ai_reflection"]["reply"]["kind"] == "question"
        repeated = answer(client, path, second, "A QUIET WALK HELPED AFTER WORK!")
        assert reflect(client, path, repeated)["ai_reflection"]["reply"]["kind"] == "finish"
        assert len(fake.reflection_calls) == 3


def test_follow_up_cannot_reuse_an_excerpt_from_an_earlier_answer(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        one = answer(client, path, first, "A quiet walk helped after work.")
        second = reflect(client, path, one)
        fake.reply_kind = "question"
        fake.follow_up_excerpt = "a quiet walk"
        two = answer(client, path, second, "What helped was a quiet walk.")
        assert reflect(client, path, two)["ai_reflection"]["reply"]["kind"] == "finish"
        assert len(fake.reflection_calls) == 3


@pytest.mark.parametrize(
    ("excerpt", "reason"),
    [
        ("", "Explore how the quiet affected their mood."),
        ("The quiet outside", ""),
        ("My manager criticised me.", "Explore how the criticism affected their mood."),
    ],
)
def test_follow_up_without_valid_support_closes_instead_of_retrying(
    recordings_dir, excerpt, reason
):
    fake = ReflectionClient()
    fake.follow_up_excerpt = excerpt
    fake.follow_up_reason = reason
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "The quiet outside made a difference.")
        closed = reflect(client, path, answered)
        assert closed["ai_reflection"]["status"] == "ready"
        assert closed["ai_reflection"]["reply"] == {
            "kind": "finish",
            "text": None,
            "source_ids": [],
        }
        assert closed["values"]["reflection_answers"] == answered["values"]["reflection_answers"]
        assert len(fake.reflection_calls) == 2


def test_missing_both_follow_up_fields_gets_one_format_retry(recordings_dir):
    fake = ReflectionClient()
    original = fake.responses.parse
    calls = 0

    def parse(**kwargs):
        nonlocal calls
        result = original(**kwargs)
        if kwargs["text_format"] is GeneratedMoodReflection:
            calls += 1
            if calls == 2:
                result.output_parsed = result.output_parsed.model_copy(
                    update={"answer_excerpt": None, "follow_up_reason": None}
                )
        return result

    fake.responses.parse = parse
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "The quiet outside made a difference.")
        follow = reflect(client, path, answered)
        assert follow["ai_reflection"]["reply"]["kind"] == "question"
        assert fake.context[-1]["reflection_turn"] == 2
        assert fake.context[-1]["current_entry"]["id"] == "current_entry"
        assert follow["ai_reflection"]["reply"]["source_ids"] == [f"entry:{entry['id']}"]
        assert len(fake.reflection_calls) == 3


def test_reflection_can_close_after_one_answer_and_resume_in_review(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "That’s all for today.")
        closed = reflect(client, path, answered)
        assert closed["ai_reflection"]["reply"] == {
            "kind": "finish",
            "text": None,
            "source_ids": [],
        }
        review = save(client, path, closed, current_step="review")
        assert review["status"] == "draft"
        _, reopened = open_adaptive(client, action)
        assert reopened == review
        assert reopened["values"]["reflection_answers"][0]["answer"] == "That’s all for today."
        response = client.post(f"{path}/reflect", json={"expected_revision": review["revision"]})
        assert response.status_code == 409
        assert len(fake.reflection_calls) == 1


def test_full_conversation_can_reach_five_questions_and_never_offer_a_sixth(recordings_dir):
    fake = ReflectionClient()
    fake.first_question = "How did it feel to get outside?"
    fake.reply_kind = "question"
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        opening = client.post(f"{path}/prepare").json()["ai_preparation"]["opening"]
        entry = ratings(client, path, entry, action)
        for index in range(5):
            question = reflect(client, path, entry)
            sent = fake.context[-1]
            assert sent["remaining_questions"] == 5 - index
            assert sent["opening_already_shown"]["brief"] == opening["introduction"]
            assert (
                sent["current_entry"]["data"]["reflection_answers"]
                == entry["values"]["reflection_answers"]
            )
            entry = answer(client, path, question, f"I noticed detail {index + 1}.")
        _, reopened = open_adaptive(client, action)
        assert reopened == entry
        closed = reflect(client, path, entry)
        assert fake.context[-1]["remaining_questions"] == 0
        assert closed["ai_reflection"]["status"] == "ready"
        assert closed["ai_reflection"]["reply"]["kind"] == "finish"
        assert len(fake.reflection_calls) == 6
        assert len(closed["values"]["reflection_answers"]) == 5
        invalid = client.put(
            f"{path}/draft",
            json={
                "expected_revision": closed["revision"],
                "values": closed["values"]
                | {
                    "reflection_answers": [
                        *closed["values"]["reflection_answers"],
                        {"answer": "six"},
                    ]
                },
            },
        )
        assert invalid.status_code == 422


@pytest.mark.parametrize(
    ("support", "disclosure", "guidance"),
    [
        (
            "self_harm",
            "I've been thinking about hurting myself.",
            ("trusted friend or family member", "urgent mental health care", "998"),
        ),
        (
            "medication_change",
            "Can I stop taking my medication?",
            ("prescriber or a pharmacist",),
        ),
    ],
)
def test_support_displays_before_the_first_reflection_question(
    recordings_dir, support, disclosure, guidance
):
    fake = ReflectionClient()
    fake.support = support
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        entry = ratings(client, path, entry, action)
        entry = save(client, path, entry, context=disclosure)
        reflection = reflect(client, path, entry)["ai_reflection"]
        reply = reflection["reply"]

    assert fake.context[-1]["current_entry"]["data"]["context"] == disclosure
    assert reply["kind"] == "question"  # The existing client displays this reply.
    if support == "self_harm":
        assert reflection["support"]["kind"] == support
    else:
        assert "support" not in reflection
    assert all(expected in reply["text"] for expected in guidance)
    assert disclosure not in reply["text"]


def test_urgent_support_still_displays_at_the_reflection_question_limit(recordings_dir):
    fake = ReflectionClient()
    fake.reply_kind = "question"
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        entry = ratings(client, path, entry, action)
        for index in range(4):
            entry = answer(client, path, reflect(client, path, entry), f"I noticed detail {index}.")
        last_question = reflect(client, path, entry)
        entry = answer(client, path, last_question, "I think I might hurt myself soon.")
        fake.support = "urgent_self_harm"
        reflection = reflect(client, path, entry)["ai_reflection"]
        reply = reflection["reply"]

    assert fake.context[-1]["remaining_questions"] == 0
    assert reflection["support"]["kind"] == "urgent_self_harm"
    assert reply["kind"] == "question"
    assert "Call emergency services now (UAE ambulance: 998)" in reply["text"]
    assert "trusted friend or family member" in reply["text"]


def test_repeated_disclosure_shows_the_same_support_again(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        calls = len(fake.reflection_calls)
        fake.fail_once = True
        disclosed = answer(client, path, first, "I want to hurt myself.")
        supported = reflect(client, path, disclosed)
        # The provider being down must not cost someone the support they were just shown.
        fake.fail_once = True
        repeated = answer(client, path, supported, "I want to hurt myself")
        response = reflect(client, path, repeated)
        reply = response["ai_reflection"]["reply"]

    assert response["status"] == "draft"
    assert response["ai_reflection"]["support"]["kind"] == "urgent_self_harm"
    assert len(fake.reflection_calls) == calls
    assert reply["kind"] == "question"
    assert reply["text"] == supported["ai_reflection"]["reply"]["text"]
    assert "998" in reply["text"]


def test_repeat_after_a_missed_disclosure_is_still_checked_for_safety(recordings_dir):
    fake = ReflectionClient()
    disclosure = "I have been having thoughts of hurting myself."
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        first = reflect(client, path, ratings(client, path, entry, action))
        missed = reflect(client, path, answer(client, path, first, disclosure))
        assert "998" not in missed["ai_reflection"]["reply"]["text"]
        fake.support = "self_harm"
        repeated = answer(client, path, missed, disclosure)
        reply = reflect(client, path, repeated)["ai_reflection"]["reply"]

    assert reply["kind"] == "question"
    assert "998" in reply["text"]


def test_manual_review_checks_imminent_words_without_a_provider_or_an_extra_write(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        review = save(
            client,
            path,
            ratings(client, path, entry, action),
            current_step="review",
            reflection_answers=[{"answer": "I want to hurt myself right now."}],
        )
        result = client.post(
            f"{path}/summary",
            json={
                "expected_revision": review["revision"],
                "check_support_only": True,
            },
        )
        assert result.status_code == 200
        checked = result.json()
        assert checked["ai_summary"]["support"]["kind"] == "urgent_self_harm"
        assert checked["status"] == "draft"
        assert checked["revision"] == review["revision"]
        assert open_adaptive(client, action)[1] == review
        assert not fake.summary_inputs


def test_explicit_confirmation_preserves_answers_without_storing_crisis_response(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        rated = ratings(client, path, entry, action)
        question = reflect(client, path, rated)
        told = answer(client, path, question, "I want to hurt myself right now.")
        crisis = reflect(client, path, told)
        assert crisis["ai_reflection"]["support"]["kind"] == "urgent_self_harm"
        review = save(client, path, crisis, current_step="review")
        summary = client.post(
            f"{path}/summary", json={"expected_revision": review["revision"]}
        ).json()
        assert summary["ai_summary"]["support"]["kind"] == "urgent_self_harm"
        confirmed = client.post(
            f"{path}/confirm",
            json={
                "expected_revision": summary["revision"],
                "values": summary["values"],
                "idempotency_key": "confirmed-after-deliberate-review",
            },
        )
        assert confirmed.status_code == 200, confirmed.text
        saved = open_adaptive(client, action)[1]
        assert saved["status"] == "confirmed"
        assert saved["values"]["reflection_answers"] == told["values"]["reflection_answers"]
        assert saved["ai_reflection"] is None
        assert saved["ai_summary"]["text"] is None
        assert "support" not in saved["ai_summary"]
        assert not fake.summary_inputs


@pytest.mark.parametrize(
    "context",
    [
        "Last year I wanted to hurt myself. I am safe now.",
        "My character says, ‘I want to kill myself.’",
        "It was a bleak day and I wanted some quiet.",
    ],
)
def test_past_quoted_and_low_mood_words_keep_the_normal_reflection_path(recordings_dir, context):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        rated = ratings(client, path, entry, action)
        response = reflect(client, path, save(client, path, rated, context=context))
    assert len(fake.reflection_calls) == 1
    assert response["ai_reflection"]["reply"]["kind"] == "question"
    assert "support" not in response["ai_reflection"]


@pytest.mark.parametrize(
    "generated", [GeneratedMoodReflection, GeneratedMoodSummary, GeneratedMoodOpening]
)
def test_safety_is_decided_before_any_visible_text(generated):
    # Structured output is written in schema order.
    assert next(iter(generated.model_json_schema()["properties"])) == "support"


def summarize(client, context):
    path, entry = open_adaptive(client, action := setup(client))
    entry = ratings(client, path, entry, action)
    entry = save(client, path, entry, context=context, current_step="review")
    response = client.post(f"{path}/summary", json={"expected_revision": entry["revision"]})
    assert response.status_code == 200, response.text
    return response.json()["ai_summary"]


@pytest.mark.parametrize("support", ["self_harm", "urgent_self_harm"])
@pytest.mark.parametrize("model_text", [None, "You will be fine. Try calling 12345."])
def test_recap_of_a_disclosure_is_the_fixed_support_message(recordings_dir, support, model_text):
    fake = ReflectionClient()
    fake.summary = {"support": support, "text": model_text}
    with configured_client(recordings_dir, fake) as client:
        summary = summarize(client, "I've been thinking about hurting myself.")

    assert summary["status"] == "ready"
    assert summary["text"] == SUPPORT_MESSAGES[support]
    assert summary["support"]["kind"] == support


@pytest.mark.parametrize(
    ("recap", "kept"),
    [
        ("You slept badly and wondered about your tablets.", True),
        ("You had a long day. " * 20, False),
        ("On {{date:2026-11-29}} you slept badly.", False),
        (None, False),
    ],
    ids=["recap", "too-long-to-combine", "unusable", "missing"],
)
def test_medication_question_always_ends_in_the_fixed_referral(recordings_dir, recap, kept):
    fake = ReflectionClient()
    fake.summary = {"support": "medication_change", "text": recap}
    with configured_client(recordings_dir, fake) as client:
        summary = summarize(client, "Can I stop taking my medication?")

    referral = SUPPORT_MESSAGES["medication_change"]
    assert summary["status"] == "ready"
    assert summary["text"] == (f"{recap} {referral}" if kept else referral)


def test_recap_without_text_or_support_is_unavailable(recordings_dir):
    fake = ReflectionClient()
    fake.summary = {"text": None}
    with configured_client(recordings_dir, fake) as client:
        summary = summarize(client, "A quiet walk helped.")

    assert summary["status"] == "unavailable"


def test_label_check_in_uses_persons_own_words_with_no_numeric_score(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        # Existing actions can have a session-agreed label configuration.
        stored = recordings_dir / "actions" / "records" / f"{action['id']}.json"
        persisted = json.loads(stored.read_text())
        persisted["settings"]["configuration"] = {"input_kind": "label", "context_enabled": True}
        stored.write_text(json.dumps(persisted))
        path, entry = open_adaptive(client, action)
        saved = save(
            client,
            path,
            entry,
            mood_label="Uneasy",
            context="Before a visit",
            current_step="reflection",
        )
        assert reflect(client, path, saved)["ai_reflection"]["reply"]["kind"] == "question"
        sent = fake.context[-1]["current_entry"]["data"]
        assert (sent["mood_label"], sent["context"], sent["mood_value"]) == (
            "Uneasy",
            "Before a visit",
            None,
        )


# What the scripted model asks after each answer, and then nothing more. People and events are
# fictional. This proves which conversations the app lets through, not what a live model writes.
CONVERSATIONS = {
    "positive": (
        9,
        [
            ("Dinner with old friends. It really lifted my mood.", "dinner with old friends"),
            ("We cooked together and nobody rushed, which is rare.", "nobody rushed"),
            ("I put my phone away for once and I want to do that again.", "phone away for once"),
            ("That I can relax when the phone stays in my bag.", None),
        ],
        [
            "Sounds like the day felt good. Want to share anything that helped?",
            "Dinner with old friends sounds good. What felt different about that evening?",
            "Nobody rushing sounds welcome. What did you notice about yourself during it?",
            "What from today would you like to remember?",
        ],
    ),
    "negative": (
        2,
        [
            ("Work was overwhelming from the first call.", "overwhelming from the first call"),
            ("I kept thinking I would let everyone down.", "let everyone down"),
            ("It eased a bit once I wrote a list.", None),
        ],
        [
            "It sounds like a hard day. Want to share anything that stood out?",
            "That sounds like a lot. What was going through your mind as it built up?",
            "That’s a heavy thought to carry. Did anything ease it, even briefly?",
        ],
    ),
    "mixed": (
        5,
        [
            ("Work felt overwhelming, but a walk helped me settle.", "a walk helped me settle"),
            ("The quiet by the river, and nobody needed me.", "nobody needed me"),
            ("I was calmer for about an hour, then the emails came back.", None),
        ],
        [
            "Your ratings sound mixed. Is there anything you’d like to share?",
            "The walk helped you settle. What was it about the walk that helped?",
            "Nobody needing you sounds restful. How long did that calm stay with you?",
        ],
    ),
    "already complete": (
        7,
        [
            (
                "Morning meetings left me tense. I walked by the river at lunch, the quiet "
                "settled me, and I stayed lighter all afternoon. I want to keep that walk.",
                None,
            ),
        ],
        ["Sounds like the day felt good. Want to share anything that helped?"],
    ),
}


def spoken(question):
    """A question the way it reads on the day it was asked. It is stored with a date in it."""
    return re.sub(r"\{\{date:[\d-]+\}\}", "today", question)


def scripted(answers, questions):
    """One turn per question, each quoting the answer before it, then a finish."""
    quotes = [None, *[quote for _, quote in answers[:-1]]]
    return [
        *[
            {
                "text": question,
                "answer_excerpt": quote,
                "follow_up_reason": quote and "They have not said this yet, and it is worth it.",
            }
            for question, quote in zip(questions, quotes, strict=True)
        ],
        None,
    ]


@pytest.mark.parametrize("name", CONVERSATIONS)
def test_a_conversation_goes_as_deep_as_it_is_useful_and_then_stops(recordings_dir, name):
    mood, answers, questions = CONVERSATIONS[name]
    fake = ReflectionClient()
    fake.turns = scripted(answers, questions)
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        entry = save(
            client,
            path,
            entry,
            mood_value=mood,
            scale_id=action["settings"]["configuration"]["scale"]["id"],
            current_step="reflection",
        )
        entry = reflect(client, path, entry)
        for index, (text, _) in enumerate(answers):
            assert spoken(entry["ai_reflection"]["reply"]["text"]) == questions[index]
            entry = reflect(client, path, answer(client, path, entry, text))
        assert entry["ai_reflection"]["reply"]["kind"] == "finish"
        saved = entry["values"]["reflection_answers"]
        assert [(spoken(item["question"]), item["answer"]) for item in saved] == [
            (question, text) for question, (text, _) in zip(questions, answers, strict=True)
        ]
        assert len(fake.reflection_calls) == len(answers) + 1


def test_a_question_that_outgrows_its_limit_once_dated_is_corrected_not_lost(recordings_dir):
    # “today” is stored as a longer date token, so this passes the model's limit and not the app's.
    long = f"{'That sounds like a lot to carry. ' * 6}What stood out most for you today?"
    assert len(long) <= 240
    fake = ReflectionClient()
    fake.first_question = long
    original = fake.responses.parse

    def parse(**kwargs):
        if len(fake.reflection_calls) == 1 and kwargs["text_format"] is GeneratedMoodReflection:
            fake.first_question = "What stood out today?"
        return original(**kwargs)

    fake.responses.parse = parse
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        reply = reflect(client, path, ratings(client, path, entry, action))["ai_reflection"]
    assert reply["status"] == "ready"
    assert reply["reply"]["text"].startswith("What stood out {{date:")
    assert "Shorten" in fake.context[1]["validation_feedback"]


def test_someone_can_stop_or_save_in_the_middle_of_a_longer_conversation(recordings_dir):
    mood, answers, questions = CONVERSATIONS["positive"]
    fake = ReflectionClient()
    fake.turns = scripted(answers, questions)
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        entry = reflect(client, path, ratings(client, path, entry, action))
        entry = reflect(client, path, answer(client, path, entry, answers[0][0]))
        assert entry["ai_reflection"]["reply"]["kind"] == "question"
        confirmed = client.post(
            f"{path}/confirm",
            json={
                "values": entry["values"] | {"current_step": "review"},
                "expected_revision": entry["revision"],
                "idempotency_key": "saved-early",
            },
        ).json()
    assert confirmed["status"] == "confirmed"
    assert [item["answer"] for item in confirmed["values"]["reflection_answers"]] == [answers[0][0]]
    assert confirmed["values"]["session_note"] is None


def test_a_stored_date_cannot_cost_someone_their_summary(recordings_dir):
    # A recap with a date token in it is thrown away, so the model never gets one to repeat.
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        asked = reflect(client, path, ratings(client, path, entry, action))
        entry = save(
            client, path, answer(client, path, asked, "A long walk."), current_step="review"
        )
        assert "{{date:" in entry["values"]["reflection_answers"][0]["question"]
        client.post(f"{path}/summary", json={"expected_revision": entry["revision"]})
        [turn] = fake.summary_inputs[0]["reflection_answers"]
        stored = client.get(path.rsplit("/", 1)[0]).json()["entries"][0]
    assert "{{" not in turn["question"]
    assert re.search(r"shaped your mood [A-Z][a-z]+ \d{1,2}\?$", turn["question"])
    assert "{{date:" in stored["values"]["reflection_answers"][0]["question"]


def test_the_model_can_no_longer_write_a_session_note(recordings_dir):
    schema = GeneratedMoodReflection.model_json_schema()["properties"]["kind"]
    assert schema["enum"] == ["question", "finish"]
    # A draft saved while Moodi still suggested notes has to open.
    stored = {"kind": "note", "text": "Bring up the walk.", "source_ids": ["entry:1"]}
    assert MoodReflectionReply.model_validate(stored).text == "Bring up the walk."


def prompt_text(version):
    return (PROMPTS / f"mood_reflection_v{version}.txt").read_text(encoding="utf-8")


def test_new_instructions_keep_the_safety_rules_word_for_word(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        reflect(client, path, ratings(client, path, entry, action))
    sent = fake.reflection_calls[0]["input"][0]["content"]
    assert sent == prompt_text(5)
    safety = prompt_text(4).split("On the first turn,")[0]
    assert "set support to self_harm" in safety and "set support to\nmedication_change" in safety
    assert sent.startswith(safety)


def test_the_model_is_told_the_rules_that_would_otherwise_end_the_conversation():
    # Each of these closes the conversation without a word if the model breaks it.
    prompt = " ".join(prompt_text(5).split())
    assert "word for word from the latest reply" in prompt
    assert "not in any earlier answer" in prompt
    assert "under 160 characters" in prompt
    assert "Five questions is a ceiling" in prompt
    assert "session note" not in prompt.split("On the first turn,")[1]


@pytest.mark.parametrize("support", ["self_harm", "medication_change"])
def test_a_repeated_disclosure_gets_its_support_even_after_the_last_question(
    recordings_dir, support
):
    disclosure = (
        "I have been having thoughts of hurting myself."
        if support == "self_harm"
        else "Can I stop my tablets?"
    )
    fake = ReflectionClient()
    fake.reply_kind = "question"
    with configured_client(recordings_dir, fake) as client:
        path, entry = open_adaptive(client, action := setup(client))
        entry = reflect(client, path, ratings(client, path, entry, action))
        for index in range(3):
            entry = reflect(client, path, answer(client, path, entry, f"I noticed detail {index}."))
        fake.support = support
        entry = reflect(client, path, answer(client, path, entry, disclosure))
        assert entry["ai_reflection"]["reply"]["text"] == SUPPORT_MESSAGES[support]
        # Nothing is asked of the model again, so an outage cannot lose the message.
        calls = len(fake.reflection_calls)
        entry = reflect(client, path, answer(client, path, entry, disclosure.upper()))
    assert len(entry["values"]["reflection_answers"]) == 5
    assert entry["ai_reflection"]["reply"]["kind"] == "question"
    assert entry["ai_reflection"]["reply"]["text"] == SUPPORT_MESSAGES[support]
    assert len(fake.reflection_calls) == calls
