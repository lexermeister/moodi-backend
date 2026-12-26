"""What a Wave request lets the provider keep in its prompt cache. No model is called."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from openai import OpenAI

from app.schemas.wave import WaveDecision
from app.services.transcription import OpenAIReviewPlanner
from scripts import evaluate_wave
from tests.test_wave_benchmark import maya_plan
from tests.wave_chat_fixture import wave_provider

INSTRUCTIONS = Path("app/prompts/wave_agent_v1.txt").read_text(encoding="utf-8")
FACTS = {"message": "I’m on the lobby step", "history": [], "allowed": ["reply_wave"]}
REPLY = WaveDecision(choice="reply_wave", question="Hello.")


def ask(model: str) -> dict:
    """The request Wave makes on this model."""
    sent = {}

    def parse(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(output_parsed=REPLY)

    client = SimpleNamespace(responses=SimpleNamespace(parse=parse))
    OpenAIReviewPlanner("key", model, "none", client).decide_wave(FACTS, 5)
    return sent


def written_to_cache(request: dict) -> str:
    """Everything up to the last breakpoint. By default that is the end of the last message."""
    explicit = request.get("prompt_cache_options", {}).get("mode") == "explicit"
    blocks = [
        block if isinstance(block, dict) else {"text": block}
        for message in request["input"]
        for block in (
            message["content"] if isinstance(message["content"], list) else [message["content"]]
        )
    ]
    marked = [n for n, block in enumerate(blocks) if "prompt_cache_breakpoint" in block]
    last = (marked[-1] if marked else -1) if explicit else len(blocks) - 1
    schema = json.dumps(request["text_format"].model_json_schema())
    return "\n".join([schema, *(block["text"] for block in blocks[: last + 1])])


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-5.6", "gpt-5.6-luna", "gpt-6.2-sol"])
def test_wave_ends_the_cached_part_after_its_instructions(model):
    request = ask(model)
    system, user = request["input"]
    breakpoint = {"mode": "explicit"}
    assert request["prompt_cache_options"] == {"mode": "explicit"}
    assert system["role"] == "system"
    assert system["content"] == [
        {"type": "input_text", "text": INSTRUCTIONS, "prompt_cache_breakpoint": breakpoint}
    ]
    # The model reads the same facts as before, in the same order.
    assert user == {"role": "user", "content": json.dumps(FACTS)}


@pytest.mark.parametrize(
    "model", ["gpt-5.5", "gpt-5", "gpt-5-codex", "gpt-4.1", "gpt-4o-mini", "chat-latest", "other"]
)
def test_a_model_without_breakpoints_gets_the_plain_request(model):
    request = ask(model)
    assert "prompt_cache_options" not in request
    assert request["input"] == [
        {"role": "system", "content": INSTRUCTIONS},
        {"role": "user", "content": json.dumps(FACTS)},
    ]


@pytest.mark.parametrize("model", ["gpt-6-luna", "gpt-4.1"])
def test_wave_requests_stay_stateless(model):
    request = ask(model)
    assert request["store"] is False
    assert not {
        "conversation",
        "previous_response_id",
        "prompt_cache_key",
        "prompt_cache_retention",
    } & set(request)
    assert "ttl" not in request.get("prompt_cache_options", {})


def test_the_cached_part_is_the_same_for_every_turn_and_workspace(tmp_path):
    requests = []
    provider = wave_provider()
    parse = provider.responses.parse

    def respond(**kwargs):
        requests.append(kwargs)
        return parse(**kwargs)

    provider.responses.parse = respond
    past = json.loads(evaluate_wave.PAST.read_text())
    with evaluate_wave.local_site(provider, tmp_path) as client:
        # Two people: one with a few chats and drafts, one with records from before.
        workspaces = [evaluate_wave.open_workspace(client)]
        evaluate_wave.summarize_session(client)
        actions = maya_plan()
        evaluate_wave.load_plan(client, actions)
        evaluate_wave.run_chats(client, actions, lambda *_: [])
        workspaces.append(evaluate_wave.open_workspace(client))
        evaluate_wave.load_plan(client, actions)
        evaluate_wave.load_past(client, actions, past)
        questions = [c for c in evaluate_wave.MEMORY_CHATS if c["name"] == "recall_note"]
        evaluate_wave.run_chats(client, actions, lambda *_: [], questions)

    wave = [request for request in requests if request["text_format"] is WaveDecision]
    facts = [json.loads(request["input"][1]["content"]) for request in wave]
    assert any(fact["history"] for fact in facts)
    assert any(fact["observations"].get("memory", {}).get("found") for fact in facts)

    cached = {written_to_cache(request) for request in wave}
    assert len(cached) == 1
    kept = cached.pop()
    assert INSTRUCTIONS in kept
    private = [
        *workspaces,
        *(fact["message"] for fact in facts),
        *(fact["today"] for fact in facts),
        *(action["settings"]["exact_task"] for action in actions),
        *(note["text"] for note in past["notes"]),
    ]
    assert [text for text in private if text in kept] == []

    # Every other request, such as the session summary, is as it was.
    others = [request for request in requests if request["text_format"] is not WaveDecision]
    assert others and all("prompt_cache_options" not in request for request in others)


def test_the_sdk_sends_the_breakpoint_to_the_provider():
    bodies = []

    def answer(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        text = {"type": "output_text", "text": REPLY.model_dump_json(), "annotations": []}
        message = {"id": "m", "type": "message", "role": "assistant", "status": "completed"}
        return httpx.Response(
            200,
            json={
                "id": "r",
                "object": "response",
                "created_at": 0,
                "status": "completed",
                "model": "gpt-6-luna",
                "output": [message | {"content": [text]}],
                "parallel_tool_calls": False,
                "tool_choice": "auto",
                "tools": [],
            },
        )

    client = OpenAI(api_key="test", http_client=httpx.Client(transport=httpx.MockTransport(answer)))
    planner = OpenAIReviewPlanner("test", "gpt-6-luna", "none", client)
    assert planner.decide_wave(FACTS, 5) == REPLY
    [body] = bodies
    assert body["prompt_cache_options"] == {"mode": "explicit"}
    assert body["input"][0]["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit"}
    assert body["store"] is False
