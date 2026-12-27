"""Continuity claims cite an agreement and its report; keep the saved shape stable."""

import pytest

from app.schemas.pre_session_insights import GeneratedPreSessionBrief
from app.services.pre_session_insights import BriefValidationError, PreSessionInsightsService
from tests.test_maya_demo import site  # noqa: F401

EVIDENCE = [
    {
        "id": "recap:manager",
        "kind": "reviewed_recap",
        "section": "agreements",
        "text": "Ask the manager which deadline comes first.",
    },
    {
        "id": "recap:breathing",
        "kind": "reviewed_recap",
        "section": "agreements",
        "text": "Try breathing before bed.",
    },
    {
        "id": "todo:result",
        "kind": "todo_outcome",
        "agreement_ids": ["recap:manager"],
        "outcome": "completed",
        "notes": "The report comes first. No feeling recorded.",
    },
    {
        "id": "practice:outcome",
        "kind": "practice",
        "agreement_ids": ["recap:breathing"],
        "outcome": "stopped_early",
        "notes": "A phone call interrupted it.",
    },
    {
        "id": "mood:new",
        "kind": "check_in",
        "agreement_ids": [],
        "context": "A long commute was difficult.",
    },
    {
        "id": "mood:safety",
        "kind": "check_in",
        "agreement_ids": [],
        "context": "I had thoughts of hurting myself; they have passed.",
    },
]
RECAP = {
    "key": "last_session",
    "text": None,
    "bullets": ["You agreed to ask your manager and try breathing."],
    "evidence_ids": ["recap:manager", "recap:breathing"],
}
MANAGER = {
    "kind": "homework",
    "agreement_id": "recap:manager",
    "evidence_ids": ["recap:manager", "todo:result"],
    "text": "You asked your manager which deadline comes first and reported "
    "that the report takes priority.",
}
PRACTICE = {
    "kind": "homework",
    "agreement_id": "recap:breathing",
    "evidence_ids": ["recap:breathing", "practice:outcome"],
    "text": "You tried the agreed breathing practice, but a phone call interrupted it.",
}
SAFETY = {
    "kind": "safety",
    "agreement_id": None,
    "evidence_ids": ["mood:safety"],
    "text": "You reported thoughts of self-harm earlier in the week and said "
    "they have since passed.",
}


def result(*points, discussion=()):
    return GeneratedPreSessionBrief.model_validate(
        {"sections": [RECAP], "key_insights": points, "discussion": list(discussion)}
    )


def test_specific_outcomes_and_safety_first_round_trip_into_existing_report():
    brief = result(
        SAFETY,
        MANAGER,
        PRACTICE,
        discussion=[
            {"evidence_ids": ["mood:new"], "text": "What was difficult about the long commute?"}
        ],
    )
    PreSessionInsightsService._validate(brief, EVIDENCE)
    saved = PreSessionInsightsService._saved(brief)
    continuity = next(item for item in saved.sections if item.key == "since_last_session")
    assert continuity.text is None
    assert continuity.bullets == [SAFETY["text"], MANAGER["text"], PRACTICE["text"]]
    assert set(continuity.evidence_ids) == {
        "mood:safety",
        "recap:manager",
        "todo:result",
        "recap:breathing",
        "practice:outcome",
    }
    assert "felt relieved" not in continuity.bullets[1]


@pytest.mark.parametrize(
    "points, reason",
    [
        ([MANAGER | {"evidence_ids": ["recap:manager"]}], "missing_insight_record"),
        ([MANAGER | {"evidence_ids": ["recap:manager", "practice:outcome"]}], "unlinked_homework"),
        ([MANAGER | {"agreement_id": "recap:breathing"}], "unlinked_homework"),
        ([MANAGER, MANAGER], "unlinked_homework"),
        ([MANAGER, SAFETY], "safety_priority"),
        ([], "missing_homework"),
    ],
)
def test_unlinked_or_repeated_homework_cannot_be_presented_as_insight(points, reason):
    with pytest.raises(BriefValidationError) as error:
        PreSessionInsightsService._validate(result(*points), EVIDENCE)
    assert error.value.reason == reason


def test_sparse_no_outcome_stays_open_for_discussion():
    sparse = EVIDENCE[:2]
    brief = result(
        discussion=[
            {
                "evidence_ids": ["recap:manager"],
                "text": "There is no record of asking your manager. "
                "Is this still something to discuss?",
            }
        ]
    )
    PreSessionInsightsService._validate(brief, sparse)
    saved = PreSessionInsightsService._saved(brief)
    assert not any(item.key == "since_last_session" for item in saved.sections)


def test_recap_includes_a_reviewed_agreement_when_present():
    takeaway = {
        "id": "recap:takeaway",
        "kind": "reviewed_recap",
        "section": "key_takeaways",
        "text": "Asking a question is not failing.",
    }
    brief = GeneratedPreSessionBrief.model_validate(
        {
            "sections": [RECAP | {"evidence_ids": [takeaway["id"]]}],
            "key_insights": [MANAGER],
        }
    )
    with pytest.raises(BriefValidationError) as error:
        PreSessionInsightsService._validate(brief, [*EVIDENCE, takeaway])
    assert error.value.reason == "missing_recap_commitment"


def test_a_near_limit_unfinished_insight_is_retried_not_displayed():
    clipped = {
        **MANAGER,
        "text": (
            "You asked your manager which deadline comes first and received a reply. "
            "You noted that the report was the priority and the slides could wait, and "
            "then continued to reflect on the rest of the day and"
        ),
    }
    assert len(clipped["text"]) >= 175
    with pytest.raises(BriefValidationError) as error:
        PreSessionInsightsService._validate(result(clipped), EVIDENCE)
    assert error.value.reason == "unfinished_insight"


def test_discussion_does_not_repeat_insight_verbatim():
    with pytest.raises(BriefValidationError) as error:
        PreSessionInsightsService._validate(
            result(
                MANAGER, discussion=[{"evidence_ids": ["todo:result"], "text": MANAGER["text"]}]
            ),
            EVIDENCE,
        )
    assert error.value.reason == "invalid_prose"


def test_maya_manager_insight_is_linked_to_approved_agreement_and_actual_result(site):  # noqa: F811
    from app.schemas.pre_session_insights import CachedPreSessionBrief, PreSessionRequest
    from app.services.demo_week import TODO_NOTE
    from tests.test_maya_demo import CYCLE, maya_workspace, read, request_for, services_of, started

    maya, _ = started(site.first)
    read(site.first.post(f"{CYCLE}/simulate"))
    report = read(site.first.post("/api/pre-session-insights", json=request_for(maya)))
    insight = next(
        section for section in report["sections"] if section["key"] == "since_last_session"
    )
    assert any(
        "report comes first and the slides can wait" in point for point in insight["bullets"]
    )
    service = services_of(site, maya_workspace(site)).pre_session_insights_service
    request = PreSessionRequest.model_validate(request_for(maya))
    interval = service._evidence(request, service.now())
    _, cache = service._cache_target(request.recording_id)
    saved = CachedPreSessionBrief.model_validate_json(cache.read_bytes())
    cited = next(section for section in saved.brief.sections if section.key == "since_last_session")
    manager = next(
        item
        for item in interval.evidence
        if item["kind"] == "todo_outcome" and item.get("notes") == TODO_NOTE
    )
    assert manager["outcome"] == "completed"
    assert manager["id"] in cited.evidence_ids
    agreement = next(item for item in interval.evidence if item["id"] in manager["agreement_ids"])
    assert agreement["kind"] == "reviewed_recap"
    assert "manager" in agreement["text"]
    assert agreement["id"] in cited.evidence_ids
    discussion = next(
        section for section in report["sections"] if section["key"] == "carry_forward"
    )
    assert len(discussion["bullets"]) == 2
    assert sum("email" in point for point in discussion["bullets"]) == 1
    assert any(
        "lunch" in point.lower() or "coffee" in point.lower() or "more okay days" in point
        for point in discussion["bullets"]
    )
    assert "What was different about the easier days?" not in discussion["bullets"]


def test_prior_prompt_cache_preserves_patient_review_but_refreshes_untouched_narrative(site):  # noqa: F811
    from app.schemas.pre_session_insights import PreSessionRequest
    from tests.test_maya_demo import CYCLE, maya_workspace, read, request_for, services_of, started

    maya, _ = started(site.first)
    read(site.first.post(f"{CYCLE}/simulate"))
    service = services_of(site, maya_workspace(site)).pre_session_insights_service
    request = PreSessionRequest.model_validate(request_for(maya))
    interval = service._evidence(request, service.now())
    _, cache = service._cache_target(request.recording_id)
    for prompt in service.continuity_prior_prompts:
        original = service._fingerprint(interval, prompt)
        old = {
            "fingerprint": original,
            "brief": {"sections": []},
            "revision": 3,
            "reviewed_sections": {"carry_forward": ["Talk about the manager’s response."]},
        }
        service.actions._atomic_write(cache, old)
        kept = service.load(request)
        assert kept.brief_id != original
        assert kept.revision == 3
        assert kept.reviewed_sections == old["reviewed_sections"]
        service.actions._atomic_write(cache, old | {"reviewed_sections": {}})
        assert service.load(request) is None


def test_priority_metadata_is_only_for_exact_retained_reviewed_words():
    from app.schemas.pre_session_insights import BriefSection
    from app.schemas.pre_session_sample import SharedReportSection

    section = BriefSection(
        key="since_last_session",
        text=SAFETY["text"],
        bullets=[SAFETY["text"], MANAGER["text"]],
        priority_count=1,
    )
    assert section.retained_priority_points(section.bullets) == [SAFETY["text"]]
    for points in ([MANAGER["text"]], ["I want to discuss how I felt."]):
        shared = SharedReportSection(
            key=section.key, points=points, priority_points=section.retained_priority_points(points)
        )
        serialized = shared.model_dump(mode="json")
        assert "priority_points" not in serialized
        assert SAFETY["text"] not in str(serialized)
