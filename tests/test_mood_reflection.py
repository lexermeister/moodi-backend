import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace

import pytest

from app.schemas.mood_preparation import GeneratedMoodReflection
from tests.test_actions import generate_candidate
from tests.test_mood_preparation import MoodClient, open_today
from tests.test_mood_setup import setup_request
from tests.test_session_insights import configured_client


class ReflectionClient(MoodClient):
    def __init__(self):
        super().__init__()
        self.reflection_calls = []
        self.context = []
        self.waiting = Event()
        self.release_reflection = None
        self.reply_kind = None
        self.first_question = None
        self.follow_up_excerpt = None
        self.fail_once = False
        self.invalid_json_once = False
        original = self.responses.parse

        def parse(**kwargs):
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
            kind = self.reply_kind or ("note" if count == 2 else "question")
            text = {
                "finish": None,
                "note": "I stepped outside after calls and came back a little more alert.",
                "question": (
                    self.first_question or "What do you think shaped your mood today?"
                    if not count
                    else "How did your mood feel when you came back inside?"
                ),
            }[kind]
            excerpt = None
            if count and kind == "question":
                excerpt = self.follow_up_excerpt or answers[-1]["answer"][:160]
            reply = GeneratedMoodReflection(
                kind=kind,
                text=text,
                source_ids=[current["id"]] if text else [],
                answer_excerpt=excerpt,
            )
            return SimpleNamespace(output_parsed=reply, _request_id="reflection-request-id")

        self.responses.parse = parse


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


def test_adaptive_opening_and_reflection_restore_through_follow_up_and_session_note(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        assert entry["adaptive"] is True
        opening = client.post(f"{path}/prepare").json()["ai_preparation"]
        assert opening["prompt_version"] == "v3"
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
        answered = answer(client, path, second, "I felt a little more alert.")
        finished = reflect(client, path, answered)
        assert finished["ai_reflection"]["reply"]["kind"] == "note"
        assert fake.context[2]["remaining_questions"] == 0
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
    ["How did your energy feel?", "Why was your mood 4 out of 10?", "Why was your mood 4/10?"],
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
        assert fake.context[2] == fake.context[1] | {"format_retry": True}
        assert fake.reflection_calls[2]["timeout"] == 15.0


def test_follow_up_cannot_cite_words_the_user_did_not_say(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "The quiet outside made a difference.")
        fake.follow_up_excerpt = "My manager criticised me."
        failed = reflect(client, path, answered)
        assert failed["ai_reflection"]["status"] == "unavailable"
        assert failed["ai_reflection"]["reply"] is None
        assert failed["values"]["reflection_answers"] == answered["values"]["reflection_answers"]

        fake.follow_up_excerpt = "The quiet outside"
        retried = reflect(client, path, failed, retry=True)
        assert retried["ai_reflection"]["reply"]["kind"] == "question"
        assert len(fake.reflection_calls) == 4


def test_reflection_can_close_after_one_answer_and_resume_in_review(recordings_dir):
    fake = ReflectionClient()
    with configured_client(recordings_dir, fake) as client:
        action = setup(client)
        path, entry = open_adaptive(client, action)
        first = reflect(client, path, ratings(client, path, entry, action))
        answered = answer(client, path, first, "Nothing more to add.")
        fake.reply_kind = "finish"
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
        assert reopened["values"]["reflection_answers"][0]["answer"] == "Nothing more to add."
        response = client.post(f"{path}/reflect", json={"expected_revision": review["revision"]})
        assert response.status_code == 409
        assert len(fake.reflection_calls) == 2
