"""Offline provider output for a fictional session with one walk and one note to agree on.

It was the first Maya sample. The app now ships a different one, and these checks keep the older
session so that they still cover an activity and a one-off to-do. See `maya_demo_fixture` for the
current sample.
"""

import json
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

from app.api import demo_transcripts as demo_transcripts_api
from app.schemas.session_insights import (
    EnjoyableActivityCandidate,
    InsightBullet,
    InsightFact,
    SessionInsightsResult,
    SuggestedSchedule,
    TodoCandidate,
    TodoWordingResult,
)
from app.services import demo_transcripts
from tests.test_session_insights import FakeOpenAIClient

WALK_SESSION = str(Path(__file__).parent / "fixtures" / "walk-and-note-session.txt")


def load_walk_session(patch=setattr) -> None:
    """Serve the older session as the first sample, dated two days ago like the other samples."""
    cases = demo_transcripts._CASES | {demo_transcripts.MAYA_CASE: (WALK_SESSION, "Maya")}
    patch(demo_transcripts, "_CASES", cases)
    # Without Maya's week, the sample has no demo clock story of its own.
    patch(demo_transcripts_api, "MAYA_CASE", None)


SUMMARY = "Wearing shoes made it easier to go downstairs."
SECOND_POINT = "You want to find out whether you can start before you feel ready."
ACTIVITY = (
    "Walk for five minutes on the second evening after the session. "
    "Count the lobby as a shorter attempt."
)
TODO = "Privately note one work request you agreed to before checking whether it was urgent."


def fictional_review_provider(*, with_actions: bool = True) -> FakeOpenAIClient:
    client = FakeOpenAIClient()
    parse = client.responses.parse

    def parse_sample(**kwargs):
        if kwargs["text_format"] is TodoWordingResult:
            return SimpleNamespace(output_parsed=None)
        response = parse(**kwargs)
        data = json.loads(kwargs["input"][1]["content"].split("\n", 1)[1])
        if kwargs["text_format"] is not SessionInsightsResult or not any(
            "I'll write it in my private notes within three days" in segment["text"]
            for segment in data["segments"]
        ):
            return response
        result = response.output_parsed
        session_date = date.fromisoformat(data["session_date"])
        result.facts = [
            InsightFact(id="F1", kind="client_report", text=SUMMARY, source_ids=["S42"]),
            InsightFact(id="F2", kind="goal", text=SECOND_POINT, source_ids=["S50"]),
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
                    agreed_activity="Take a five-minute walk",
                    frequency="Once",
                    timing="Second evening after the session, 7:15 p.m. Dubai time",
                    reference_period=None,
                    source_excerpt="Five minutes. The second evening after today's session.",
                    source_ids=["S46", "S48", "S50", "S52"],
                    suggested_schedule=SuggestedSchedule(
                        date=session_date + timedelta(days=2),
                        time="19:15",
                        time_zone="Asia/Dubai",
                        duration_days=None,
                        time_required=True,
                    ),
                ),
                TodoCandidate(
                    id="C2",
                    type="todo",
                    state="review_ready",
                    actor="client",
                    title="Note one work request",
                    exact_task=TODO,
                    timing=None,
                    source_excerpt="I'll write it in my private notes within three days of today",
                    source_ids=["S104", "S106"],
                    suggested_schedule=SuggestedSchedule(
                        date=session_date + timedelta(days=3),
                        time=None,
                        time_zone=None,
                        duration_days=None,
                    ),
                ),
            ]
        return response

    client.responses.parse = parse_sample
    return client
