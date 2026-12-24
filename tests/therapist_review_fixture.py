"""Offline provider output grounded in the built-in Low Mood and Activation sample."""

import json
from types import SimpleNamespace

from app.schemas.session_insights import (
    EnjoyableActivityCandidate,
    InsightBullet,
    InsightFact,
    SessionInsightsResult,
    TodoCandidate,
    TodoWordingResult,
)
from tests.test_session_insights import FakeOpenAIClient

SUMMARY = "You noticed it was easier to start when your shoes were already on."
SECOND_POINT = "You want to find out whether you can start before you feel ready."
ACTIVITY = "Walk for five minutes on Tuesday. Reaching the lobby counts as a shorter attempt."
TODO = (
    "Write one sentence about what you did and what got in the way, even if you skipped the walk."
)


def fictional_review_provider(*, with_actions: bool = True) -> FakeOpenAIClient:
    client = FakeOpenAIClient()
    parse = client.responses.parse

    def parse_sample(**kwargs):
        if kwargs["text_format"] is TodoWordingResult:
            return SimpleNamespace(output_parsed=None)
        response = parse(**kwargs)
        data = json.loads(kwargs["input"][1]["content"].split("\n", 1)[1])
        if kwargs["text_format"] is not SessionInsightsResult or not any(
            "twelve minutes" in segment["text"] for segment in data["segments"]
        ):
            return response
        result = response.output_parsed
        result.facts = [
            InsightFact(id="F1", kind="client_report", text=SUMMARY, source_ids=["S4"]),
            InsightFact(id="F2", kind="goal", text=SECOND_POINT, source_ids=["S12"]),
        ]
        result.sections[0].bullets = [
            InsightBullet(text=SUMMARY, fact_ids=["F1"], candidate_ids=[], module=None),
            InsightBullet(text=SECOND_POINT, fact_ids=["F2"], candidate_ids=[], module=None),
        ]
        if with_actions:
            result.action_candidates = [
                EnjoyableActivityCandidate(
                    id="C1",
                    type="do_enjoyable_or_meaningful_activity",
                    state="review_ready",
                    actor="client",
                    exact_task=ACTIVITY,
                    assignment_kind="specific",
                    agreed_activity="Start before you feel ready",
                    frequency="Once",
                    timing="Tuesday at 7:15 p.m.",
                    reference_period=None,
                    source_excerpt="Could it be five minutes? And just Tuesday for now.",
                    source_ids=["S10", "S12", "S14"],
                ),
                TodoCandidate(
                    id="C2",
                    type="todo",
                    state="review_ready",
                    actor="client",
                    title="Write a short note",
                    exact_task=TODO,
                    timing=None,
                    source_excerpt="Just a sentence: what I did and what got in the way.",
                    source_ids=["S16"],
                ),
            ]
        return response

    client.responses.parse = parse_sample
    return client
