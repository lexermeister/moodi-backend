"""A report calls each action what the app calls it, and a saved report is still found."""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.schemas.actions import PracticeAction, PracticeActionSettings
from app.services.pre_session_facts import action_outcome, shown_title
from app.services.pre_session_insights import (
    IntervalEvidence,
    PreSessionInsightsService,
    PreSessionRequest,
)
from tests.test_activity_attempts import action as activity
from tests.test_session_insights import FakeOpenAIClient, configured_client

INSTRUCTION = "Slow breathing with a longer breath out, without holding the breath"


def practice(task="Practise before bed", technique=INSTRUCTION):
    return PracticeAction(
        id=uuid4(),
        type="practise_relaxation_breathing",
        state="active",
        recording_id=uuid4(),
        transcript_version="fictional",
        candidate_id="practice",
        source_ids=[],
        source_excerpt="Fictional source",
        settings=PracticeActionSettings(exact_task=task, technique=technique),
        created_at=datetime.now(UTC),
        revision=1,
    )


@pytest.mark.parametrize(
    ("task", "technique", "title"),
    [
        ("Practise before bed", INSTRUCTION, "Practice breathing"),
        ("Do the breathing exercise", None, "Practice breathing"),
        ("Tense and release each muscle", "Body scan", "Practice relaxation"),
    ],
)
def test_a_practice_is_named_the_way_home_names_it(task, technique, title):
    assert shown_title(practice(task, technique)) == title


def test_an_activity_starts_with_a_capital():
    walk = activity()
    settings = walk.settings.model_copy(update={"agreed_activity": "walk by the river"})
    assert shown_title(walk.model_copy(update={"settings": settings})) == "Walk by the river"


def test_the_shown_name_does_not_change_what_a_saved_report_is_matched_by(recordings_dir):
    with configured_client(recordings_dir, FakeOpenAIClient()) as client:
        service = client.app.state.pre_session_insights_service
        found = service._evidence(PreSessionRequest(time_zone="UTC"), datetime.now(UTC))
        item = practice()
        facts = found.facts.model_copy(update={"actions": [action_outcome(item)]})
        interval = IntervalEvidence(found.period, found.evidence, facts, [shown_title(item)])
        renamed = IntervalEvidence(found.period, found.evidence, facts, ["Another name"])
        assert service._fingerprint(interval) == service._fingerprint(renamed)
        cached = SimpleNamespace(
            brief=SimpleNamespace(sections=[]), fingerprint="f", revision=1, reviewed_sections={}
        )
        report = PreSessionInsightsService._public(interval, cached)
    assert [row.title for row in report.facts.actions] == ["Practice breathing"]
    assert interval.facts.actions[0].title == INSTRUCTION
