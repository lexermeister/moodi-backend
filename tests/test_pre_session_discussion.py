"""Points to discuss come from this person's own records, one thing each, and none are made up."""

import json
from datetime import UTC, datetime
from hashlib import sha256
from uuid import uuid4

import pytest

from app.schemas.pre_session_insights import GeneratedPreSessionBrief
from app.services import pre_session_insights
from app.services.pre_session_insights import (
    LOOK_FOR_TOPICS,
    BriefValidationError,
    PreSessionInsightsService,
)
from tests.test_activity_attempts import action
from tests.test_session_insights import FakeOpenAIClient, configured_client

# A fictional potter and choir singer. Nothing here is in the demo.
EVIDENCE = [
    {"id": "recap:1", "kind": "reviewed_recap", "text": "You agreed to go back to pottery."},
    {
        "id": "activity:1",
        "kind": "activity",
        "agreement_ids": ["recap:1"],
        "outcome": "completed",
        "feelings_after": "Calmer than I expected.",
    },
    {
        "id": "activity:2",
        "kind": "activity",
        "agreement_ids": ["recap:1"],
        "outcome": "stopped_early",
        "how_it_went": "The studio got loud.",
    },
    {
        "id": "todo-outcome:1",
        "kind": "todo_outcome",
        "agreement_ids": [],
        "outcome": "partly_completed",
        "notes": "Wrote to the choir. No answer yet.",
    },
]
RECAP = {
    "key": "last_session",
    "text": None,
    "bullets": ["You agreed to go back to pottery."],
    "evidence_ids": ["recap:1"],
}
CALMER = ("You felt calmer after pottery than you expected.", ["activity:1"])
LOUD = ("One pottery evening ended when the studio got loud. What was that like?", ["activity:2"])
CHOIR = ("The choir has not answered you yet. Is that still on your mind?", ["todo-outcome:1"])


def brief(*points):
    return GeneratedPreSessionBrief.model_validate(
        {
            "sections": [RECAP],
            "discussion": [{"text": text, "evidence_ids": ids} for text, ids in points],
        }
    )


def test_separate_points_with_their_own_records_are_accepted():
    PreSessionInsightsService._validate(brief(CALMER, LOUD, CHOIR), EVIDENCE)


@pytest.mark.parametrize(
    ("points", "reason"),
    [
        ([CALMER, ("How was pottery?", ["activity:1"])], "repeated_discussion"),
        ([LOUD, CHOIR, ("What now?", ["activity:2", "todo-outcome:1"])], "repeated_discussion"),
        ([("How is your sister?", ["note:9"])], "invalid_evidence_ids"),
        ([("You went twice.", ["activity:1", "activity:1"])], "invalid_evidence_ids"),
        ([("You felt 3 points calmer.", ["activity:1"])], "invalid_prose"),
        ([("What helped in activity:1?", ["activity:1"])], "invalid_prose"),
        ([CALMER, (CALMER[0], ["activity:2"])], "invalid_prose"),
    ],
)
def test_a_point_without_its_own_record_is_refused(points, reason):
    with pytest.raises(BriefValidationError) as error:
        PreSessionInsightsService._validate(brief(*points), EVIDENCE)
    assert error.value.reason == reason


@pytest.mark.parametrize(
    ("evidence", "points", "hides"),
    [
        (EVIDENCE, [CALMER], True),
        (EVIDENCE, [], True),
        (EVIDENCE, [CALMER, CHOIR], False),
        # One thing told, or nothing but completed entries, is no reason to ask for more.
        (EVIDENCE[:2], [], False),
        ([EVIDENCE[0], EVIDENCE[1] | {"feelings_after": None}], [], False),
        (EVIDENCE[:1], [], False),
    ],
)
def test_more_points_are_only_asked_for_when_more_was_told(evidence, points, hides):
    assert PreSessionInsightsService._hides_topics(brief(*points), evidence) is hides


# --- Through the API ------------------------------------------------------------------------------


class Report(FakeOpenAIClient):
    """Write each brief from the evidence with the next of `replies`, or raise it."""

    def __init__(self, *replies):
        super().__init__()
        self.prompts = []
        original = self.responses.parse
        replies = iter(replies)

        def parse(**kwargs):
            if kwargs["text_format"] is not GeneratedPreSessionBrief:
                return original(**kwargs)
            self.prompts.append(kwargs["input"][0]["content"])
            evidence = json.loads(kwargs["input"][1]["content"])["evidence"]
            by_label = {item["activity"]: item["id"] for item in evidence}
            reply = next(replies)
            if isinstance(reply, Exception):
                raise reply
            points = [{"text": text, "evidence_ids": [by_label[label]]} for text, label in reply]
            parsed = GeneratedPreSessionBrief.model_validate({"sections": [], "discussion": points})
            return type("Response", (), {"output_parsed": parsed, "_request_id": "fictional"})

        self.responses.parse = parse


POTTERY = ("You felt calmer after pottery than you expected.", "Pottery")
SINGING = ("Choir ended early for you. What was going on?", "Choir")


def record_week(client):
    """Two different agreements, each with something to tell."""
    actions = client.app.state.action_service
    for label, outcome in (("Pottery", "completed"), ("Choir", "stopped_early")):
        active = action().model_copy(update={"id": uuid4(), "candidate_id": label})
        actions._atomic_write(actions._action_path(active.id), active.model_dump(mode="json"))
        saved = client.put(
            f"/actions/{active.id}/activity-attempts/{uuid4()}",
            json={
                "selection": {"origin": "own_idea", "label": label},
                "status": "confirmed",
                "outcome": outcome,
                "how_it_went": f"{label} went the way I wrote it down.",
                "action_revision": 1,
                "expected_revision": 0,
                "relevant_date": datetime.now(UTC).date().isoformat(),
            },
        )
        assert saved.status_code == 200, saved.text


def told_apart(monkeypatch):
    """These two actions have no session behind them, so tell them apart by their label."""
    evidence = PreSessionInsightsService._evidence

    def labelled(self, request, at):
        interval = evidence(self, request, at)
        for item in interval.evidence:
            item["agreement_ids"] = [item["activity"]]
        return interval

    monkeypatch.setattr(PreSessionInsightsService, "_evidence", labelled)


def discussion(client):
    response = client.post("/pre-session-insights", json={"time_zone": "UTC"})
    assert response.status_code == 200, response.text
    section = response.json()["sections"][3]
    assert section["key"] == "carry_forward"
    return response.json(), section


def test_one_broad_topic_is_looked_at_again(recordings_dir, monkeypatch):
    told_apart(monkeypatch)
    fake = Report([POTTERY], [POTTERY, SINGING])
    with configured_client(recordings_dir, fake) as client:
        record_week(client)
        report, section = discussion(client)
        assert section["bullets"] == [POTTERY[0], SINGING[0]]
        assert section["text"] == f"{POTTERY[0]}\n{SINGING[0]}"
        assert LOOK_FOR_TOPICS in fake.prompts[1]
        # The points are saved and edited like every other section.
        edit = {
            "time_zone": "UTC",
            "brief_id": report["brief_id"],
            "expected_revision": 1,
            "reviewed_sections": {"carry_forward": [SINGING[0], "My own question."]},
        }
        edited = client.put("/pre-session-insights", json=edit)
        assert edited.status_code == 200, edited.text
        kept = client.get("/pre-session-insights", params={"time_zone": "UTC"}).json()
        assert kept["reviewed_sections"]["carry_forward"] == [SINGING[0], "My own question."]
        assert len(fake.prompts) == 2


@pytest.mark.parametrize(
    "second",
    [
        [POTTERY],
        [("You felt 3 points better.", "Pottery"), SINGING],
        TimeoutError("PRIVATE PROVIDER ERROR"),
    ],
    ids=["nothing more to ask", "an invalid answer", "no answer"],
)
def test_a_second_look_never_costs_the_first_report(recordings_dir, monkeypatch, second):
    told_apart(monkeypatch)
    fake = Report([POTTERY], second)
    with configured_client(recordings_dir, fake) as client:
        record_week(client)
        _, section = discussion(client)
    assert section["bullets"] == [POTTERY[0]] and len(fake.prompts) == 2


def test_a_first_failure_is_still_reported(recordings_dir):
    fake = Report(TimeoutError("PRIVATE PROVIDER ERROR"))
    with configured_client(recordings_dir, fake) as client:
        record_week(client)
        response = client.post("/pre-session-insights", json={"time_zone": "UTC"})
        assert response.status_code >= 500 and "PRIVATE" not in response.text
    assert len(fake.prompts) == 1


def test_a_report_with_one_topic_keeps_its_edits(recordings_dir):
    """The version before this one saved a single text. Its edits and revision stay."""
    fake = Report()
    with configured_client(recordings_dir, fake) as client:
        record_week(client)
        service = client.app.state.pre_session_insights_service
        request = pre_session_insights.PreSessionRequest(time_zone="UTC")
        interval = service._evidence(request, datetime.now(UTC))
        binding = [
            service.generator.model,
            service.one_topic_prompt,
            interval.period["session_date"],
            interval.period["period_start"],
            interval.evidence,
            interval.facts.model_dump(mode="json", exclude={"eligible_days"}),
        ]
        old_id = sha256(
            json.dumps(binding, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        topic = {
            "key": "carry_forward",
            "text": "What stood out this week?",
            "bullets": [],
            "evidence_ids": [interval.evidence[0]["id"]],
        }
        _, cache = service._cache_target(None)
        service.actions._atomic_write(
            cache,
            {
                "fingerprint": old_id,
                "brief": {"sections": [topic]},
                "revision": 3,
                "reviewed_sections": {"mood": ["Mostly steady."]},
            },
        )
        kept = client.get("/pre-session-insights", params={"time_zone": "UTC"}).json()
    assert kept["revision"] == 3 and kept["reviewed_sections"] == {"mood": ["Mostly steady."]}
    assert kept["sections"][3]["text"] == topic["text"]
    assert fake.prompts == []
