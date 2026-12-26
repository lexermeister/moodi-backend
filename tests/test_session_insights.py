import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.schemas.session_insights import (
    EnjoyableActivityCandidate,
    InsightBullet,
    InsightFact,
    InsightReviewFlag,
    InsightSection,
    MoodScaleDefinition,
    RecordMoodCandidate,
    RecordMoodConfiguration,
    SessionInsightsResult,
)
from app.services.session_insights import SessionInsightsService
from app.services.transcript_store import CompletedTranscription, TranscriptStore, TranscriptTurn
from app.services.transcription import RoleAttributionDecision


class FakeTranscriptions:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def create(self, **kwargs: Any) -> Any:
        audio_file = kwargs.pop("file")
        self.calls.append({**kwargs, "audio_bytes": audio_file.read()})
        return SimpleNamespace(
            text="What would be useful today? I want to understand my anxiety.",
            segments=[
                SimpleNamespace(speaker="speaker-a", text="What would be useful today?"),
                SimpleNamespace(speaker="speaker-b", text="I want to understand my anxiety."),
            ],
            languages=[SimpleNamespace(code="en")],
        )


class FakeResponses:
    def __init__(
        self,
        *,
        invalid_insights_count: int = 0,
        invalid_bullet_references: bool = False,
        record_mood_candidate: bool = False,
        inexact_candidate_excerpt: bool = False,
        invalid_json_first: bool = False,
        insights_error: Exception | None = None,
    ) -> None:
        self.invalid_insights_count = invalid_insights_count
        self.invalid_bullet_references = invalid_bullet_references
        self.record_mood_candidate = record_mood_candidate
        self.inexact_candidate_excerpt = inexact_candidate_excerpt
        self.invalid_json_first = invalid_json_first
        self.insights_error = insights_error
        self.calls: list[dict[str, Any]] = []
        self.insights_call_count = 0

    def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if kwargs["text_format"] is RoleAttributionDecision:
            return SimpleNamespace(
                output_parsed=RoleAttributionDecision(therapist_speaker="speaker_1"),
                _request_id="role-request-id",
            )

        assert kwargs["text_format"] is SessionInsightsResult
        self.insights_call_count += 1
        if self.invalid_json_first and self.insights_call_count == 1:
            SessionInsightsResult.model_validate_json('{"status":"draft"} trailing text')
        if self.insights_error is not None:
            raise self.insights_error

        input_data = json.loads(kwargs["input"][1]["content"].split("\n", 1)[1])
        source_id = "S999" if self.insights_call_count <= self.invalid_insights_count else "S2"
        return SimpleNamespace(
            output_parsed=SessionInsightsResult(
                session_id=input_data["session_id"],
                source_version=input_data["source_version"],
                status="draft",
                coverage_note=None,
                primary_variant="P01",
                secondary_variant=None,
                selection_note="The session focused on understanding an experience.",
                facts=[
                    InsightFact(
                        id="F1",
                        kind="client_report",
                        text="You wanted to understand your anxiety.",
                        source_ids=[source_id],
                    )
                ],
                action_candidates=(
                    [
                        RecordMoodCandidate(
                            id="C1",
                            type="record_mood",
                            state="review_ready",
                            actor="client",
                            exact_task="Record mood",
                            source_excerpt=(
                                "A paraphrase that is not in the transcript."
                                if self.inexact_candidate_excerpt
                                else "I want to understand my anxiety."
                            ),
                            frequency="once daily",
                            timing="evening",
                            reference_period="whole day",
                            start_date="2026-11-10",
                            end_date="2026-11-23",
                            duration_days=14,
                            configuration=RecordMoodConfiguration(
                                input_kind="numeric_0_10",
                                context_enabled=False,
                                scale_origin="moodi_default",
                                scale=MoodScaleDefinition(
                                    id="overall-day-mood-0-10-v1",
                                    construct="overall_day_mood",
                                    minimum=0,
                                    maximum=10,
                                    minimum_label="worst",
                                    maximum_label="best",
                                    direction="low_to_high",
                                    version="1",
                                ),
                            ),
                            unknowns=[],
                            source_ids=["S2"],
                        )
                    ]
                    if self.record_mood_candidate or self.inexact_candidate_excerpt
                    else []
                ),
                sections=[
                    InsightSection(
                        key="today_focus",
                        heading="Today's focus",
                        bullets=[
                            InsightBullet(
                                text="You wanted to understand your anxiety.",
                                fact_ids=["F999"] if self.invalid_bullet_references else ["F1"],
                                candidate_ids=[],
                                module=None,
                            )
                        ],
                    )
                ],
                review_flags=[],
            ),
            _request_id="insights-request-id",
        )


class FakeOpenAIClient:
    def __init__(
        self,
        *,
        invalid_insights_count: int = 0,
        invalid_bullet_references: bool = False,
        record_mood_candidate: bool = False,
        inexact_candidate_excerpt: bool = False,
        invalid_json_first: bool = False,
        insights_error: Exception | None = None,
    ) -> None:
        self.transcriptions = FakeTranscriptions()
        self.audio = SimpleNamespace(transcriptions=self.transcriptions)
        self.responses = FakeResponses(
            invalid_insights_count=invalid_insights_count,
            invalid_bullet_references=invalid_bullet_references,
            record_mood_candidate=record_mood_candidate,
            inexact_candidate_excerpt=inexact_candidate_excerpt,
            invalid_json_first=invalid_json_first,
            insights_error=insights_error,
        )


def upload_recording(client: TestClient) -> dict[str, Any]:
    response = client.post(
        "/recordings",
        files={"file": ("session.m4a", b"audio test bytes", "audio/mp4")},
    )
    assert response.status_code == 201
    return response.json()


@contextmanager
def configured_client(
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> Iterator[TestClient]:
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
        openai_insights_model="gpt-6-luna",
        openai_insights_reasoning_effort="none",
    )
    with TestClient(create_app(settings, transcription_client=fake_openai)) as client:
        yield client


@pytest.fixture
def fake_openai() -> FakeOpenAIClient:
    return FakeOpenAIClient()


@pytest.fixture
def insights_client(
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> Iterator[TestClient]:
    with configured_client(recordings_dir, fake_openai) as client:
        yield client


def test_insights_require_completed_transcript(
    insights_client: TestClient,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording = upload_recording(insights_client)

    response = insights_client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 409
    assert response.json() == {"detail": "Generate a transcript before requesting session insights"}
    assert fake_openai.responses.insights_call_count == 0


def test_insights_are_structured_saved_and_cached(
    insights_client: TestClient,
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording = upload_recording(insights_client)
    first_transcription = insights_client.post(f"/recordings/{recording['id']}/transcription")
    cached_transcription = insights_client.post(f"/recordings/{recording['id']}/transcription")
    assert first_transcription.status_code == cached_transcription.status_code == 200
    assert first_transcription.json() == cached_transcription.json()
    assert len(fake_openai.transcriptions.calls) == 1

    endpoint = f"/recordings/{recording['id']}/insights"
    first = insights_client.post(endpoint, json={"session_date": "2026-11-06"})
    cached = insights_client.post(endpoint, json={"session_date": "2026-11-06"})

    assert first.status_code == cached.status_code == 200
    assert first.json() == cached.json()
    payload = first.json()
    assert payload["recording_id"] == recording["id"]
    assert payload["draft_id"].startswith("sha256:")
    assert payload["source_version"].startswith("sha256:")
    assert payload["prompt_version"] == "v0.14.0"
    assert payload["model"] == "gpt-6-luna"
    assert payload["result"]["status"] == "draft"
    assert payload["result"]["sections"][0]["heading"] == "Today's focus"
    assert payload["result"]["sections"][0]["bullets"][0]["item_id"] == "B1"
    assert fake_openai.responses.insights_call_count == 1

    insight_calls = [
        call for call in fake_openai.responses.calls if call["text_format"] is SessionInsightsResult
    ]
    assert len(insight_calls) == 1
    assert insight_calls[0]["store"] is False
    assert insight_calls[0]["model"] == "gpt-6-luna"
    assert insight_calls[0]["reasoning"] == {"effort": "none"}
    source_input = json.loads(insight_calls[0]["input"][1]["content"].split("\n", 1)[1])
    assert source_input["segments"] == [
        {
            "id": "S1",
            "origin": "transcript",
            "role": "therapist",
            "text": "What would be useful today?",
        },
        {
            "id": "S2",
            "origin": "transcript",
            "role": "client",
            "text": "I want to understand my anxiety.",
        },
    ]

    stored = json.loads(
        (recordings_dir / f"{recording['id']}.insights.json").read_text(encoding="utf-8")
    )
    assert stored["request_fingerprint"]
    assert stored["result"] == payload["result"]


def test_invalid_evidence_is_regenerated_once(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient(invalid_insights_count=1)
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200
    assert fake_openai.responses.insights_call_count == 2
    assert response.json()["result"]["facts"][0]["source_ids"] == ["S2"]
    first, second = insights_requests(fake_openai)
    assert second[1] == first[1]  # The source data never changes between attempts.
    assert second[0]["content"].startswith(first[0]["content"])
    correction = second[0]["content"].removeprefix(first[0]["content"])
    assert "F1" in correction and "source_ids" in correction
    assert "S999" not in correction  # Invalid model output is not echoed back.


def test_saved_review_gains_mood_suggestion_without_regeneration(
    insights_client: TestClient, fake_openai: FakeOpenAIClient
) -> None:
    recording = upload_recording(insights_client)
    recording_id = UUID(recording["id"])
    assert insights_client.post(f"/recordings/{recording_id}/transcription").status_code == 200
    path = f"/recordings/{recording_id}/insights"
    assert insights_client.post(path, json={}).status_code == 200
    service = insights_client.app.state.session_insights_service
    completed = service.load_completed(recording_id)
    legacy_result = completed.result.model_copy(update={"action_candidates": []})
    legacy_draft_id = service._draft_id(completed.request_fingerprint, legacy_result)
    service._save(replace(completed, draft_id=legacy_draft_id, result=legacy_result))

    saved = insights_client.get(path)
    assert saved.status_code == 200, saved.text
    payload = saved.json()
    assert payload["draft_id"] == legacy_draft_id
    original = completed.response().model_dump(mode="json")
    assert payload["result"]["sections"] == original["result"]["sections"]
    [candidate] = payload["result"]["action_candidates"]
    assert candidate["type"] == "record_mood"
    assert candidate["source_ids"] == []
    assert insights_client.post(path, json={}).json() == payload
    assert fake_openai.responses.insights_call_count == 1


def test_new_summary_leads_with_takeaways_under_the_same_headings(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient()
    parse = fake_openai.responses.parse

    def parse_with_mixed_layout(**kwargs: Any) -> Any:
        response = parse(**kwargs)
        if isinstance(response.output_parsed, SessionInsightsResult):
            written = [
                ("next_time", "Before we meet again"),
                ("agreements", "Decisions and agreed next steps"),
                ("explored_practised", "What you practised"),
                ("additional_topics", "Other points worth keeping"),
                ("key_takeaways", "What changed and what got in the way"),
            ]
            response.output_parsed.sections = [
                InsightSection(
                    key=key,
                    heading=heading,
                    bullets=[InsightBullet(text=key, fact_ids=[], candidate_ids=[], module=None)],
                )
                for key, heading in written
            ]
        return response

    fake_openai.responses.parse = parse_with_mixed_layout
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200, response.text
    sections = response.json()["result"]["sections"]
    assert [(item["heading"], item["bullets"][0]["text"]) for item in sections] == [
        ("Key takeaways", "key_takeaways"),
        ("What you explored", "explored_practised"),
        ("What you agreed", "agreements"),
        ("Other points", "additional_topics"),
        ("For next time", "next_time"),
    ]
    assert [item["bullets"][0]["item_id"] for item in sections] == ["B1", "B2", "B3", "B4", "B5"]


def test_empty_section_is_dropped_without_asking_again(recordings_dir: Path) -> None:
    fake_openai = FakeOpenAIClient()
    parse = fake_openai.responses.parse

    def parse_with_empty_section(**kwargs: Any) -> Any:
        response = parse(**kwargs)
        if isinstance(response.output_parsed, SessionInsightsResult):
            response.output_parsed.sections.append(
                InsightSection(key="additional_topics", heading="Other points", bullets=[])
            )
        return response

    fake_openai.responses.parse = parse_with_empty_section
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200, response.text
    assert [item["key"] for item in response.json()["result"]["sections"]] == ["today_focus"]
    assert fake_openai.responses.insights_call_count == 1


def test_sensitive_topic_from_a_past_session_is_recorded_without_a_safety_flag(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient()
    parse = fake_openai.responses.parse

    def parse_with_safety_flag(**kwargs: Any) -> Any:
        response = parse(**kwargs)
        result = response.output_parsed
        if isinstance(result, SessionInsightsResult):
            result.review_flags = [
                InsightReviewFlag(
                    code=code, detail="Private concern", source_ids=["S2"], candidate_ids=[]
                )
                for code in ("safety_sensitive_content", "unclear_speaker")
            ]
        return response

    fake_openai.responses.parse = parse_with_safety_flag
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200, response.text
    result = response.json()["result"]
    assert [flag["code"] for flag in result["review_flags"]] == ["unclear_speaker"]
    assert result["sections"][0]["bullets"]
    assert fake_openai.responses.insights_call_count == 1


def test_summary_saved_before_the_short_layout_is_kept_as_it_was(
    insights_client: TestClient,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording = upload_recording(insights_client)
    assert insights_client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
    endpoint = f"/recordings/{recording['id']}/insights"
    assert insights_client.post(endpoint, json={}).status_code == 200

    service = insights_client.app.state.session_insights_service
    completed = service.load_completed(UUID(recording["id"]))
    call = fake_openai.responses.calls[-1]
    input_data = json.loads(call["input"][1]["content"].split("\n", 1)[1])
    del input_data["calendar"]  # Follows from session_date, so it is not part of the request.
    fingerprint = service._request_fingerprint(input_data, prompt_version="v0.12.0")
    [section] = completed.result.sections
    result = completed.result.model_copy(
        update={
            "sections": [
                section.model_copy(update={"key": "agreements", "heading": "What was agreed"}),
                section.model_copy(update={"key": "key_takeaways", "heading": "What changed"}),
            ],
            "review_flags": [
                InsightReviewFlag(
                    code="safety_sensitive_content",
                    detail="Private concern",
                    source_ids=["S2"],
                    candidate_ids=[],
                )
            ],
        }
    )
    service._save(
        replace(
            completed,
            prompt_version="v0.12.0",
            request_fingerprint=fingerprint,
            draft_id=service._draft_id(fingerprint, result),
            result=result,
        )
    )

    payload = insights_client.post(endpoint, json={}).json()

    assert payload["prompt_version"] == "v0.12.0"
    assert [item["heading"] for item in payload["result"]["sections"]] == [
        "What was agreed",
        "What changed",
    ]
    assert payload["result"]["review_flags"] == []
    assert fake_openai.responses.insights_call_count == 1


def test_stale_prompt_cache_is_regenerated(
    insights_client: TestClient,
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording = upload_recording(insights_client)
    assert insights_client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
    endpoint = f"/recordings/{recording['id']}/insights"
    first = insights_client.post(endpoint, json={})
    assert first.status_code == 200

    path = recordings_dir / f"{recording['id']}.insights.json"
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored["prompt_version"] = "v0.3"
    path.write_text(json.dumps(stored), encoding="utf-8")

    regenerated = insights_client.post(endpoint, json={})

    assert regenerated.status_code == 200
    assert regenerated.json()["prompt_version"] == "v0.14.0"
    assert fake_openai.responses.insights_call_count == 2


def test_repeated_invalid_evidence_is_not_saved(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient(invalid_insights_count=2)
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not generate session insights"}
    assert fake_openai.responses.insights_call_count == 2
    assert not (recordings_dir / f"{recording['id']}.insights.json").exists()


def test_invalid_bullet_references_do_not_reject_insights(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient(invalid_bullet_references=True)
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200
    assert fake_openai.responses.insights_call_count == 1
    bullet = response.json()["result"]["sections"][0]["bullets"][0]
    assert bullet["fact_ids"] == ["F999"]


def test_inexact_candidate_excerpt_is_rejected(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient(inexact_candidate_excerpt=True)
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not generate session insights"}
    assert fake_openai.responses.insights_call_count == 2


def insights_requests(fake: FakeOpenAIClient) -> list[list[dict[str, str]]]:
    return [
        call["input"]
        for call in fake.responses.calls
        if call["text_format"] is SessionInsightsResult
    ]


def test_malformed_provider_json_is_retried_once(recordings_dir: Path) -> None:
    fake_openai = FakeOpenAIClient(invalid_json_first=True)
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200
    assert fake_openai.responses.insights_call_count == 2
    first, second = insights_requests(fake_openai)
    assert second[1] == first[1]
    assert "response schema" in second[0]["content"].removeprefix(first[0]["content"])


def test_provider_failure_does_not_expose_details(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(
        insights_error=RuntimeError("sensitive provider failure containing transcript data")
    )
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        assert client.post(f"/recordings/{recording['id']}/transcription").status_code == 200
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not generate session insights"}
    assert "insights_provider_failed" in caplog.text
    assert "sensitive provider failure" not in caplog.text
    assert not (recordings_dir / f"{recording['id']}.insights.json").exists()


def test_explicit_mood_commitment_is_recovered_alongside_activity() -> None:
    mood_text = (
        "I'll rate my mood from zero to ten each evening around eight. "
        "I can add an energy rating if I feel like it."
    )
    activity_text = "I'll make time for something enjoyable this week."
    activity = EnjoyableActivityCandidate(
        id="C1",
        type="do_enjoyable_or_meaningful_activity",
        state="review_ready",
        actor="client",
        exact_task=activity_text,
        assignment_kind="general",
        agreed_activity=None,
        frequency="this week",
        timing=None,
        reference_period="this week",
        source_excerpt=activity_text,
        source_ids=["S2"],
    )
    result = SessionInsightsResult(
        session_id="session",
        source_version="source",
        status="draft",
        coverage_note=None,
        primary_variant="P01",
        secondary_variant=None,
        selection_note="Planning",
        facts=[InsightFact(id="F1", kind="decision", text="Plan made", source_ids=["S1"])],
        action_candidates=[activity],
        sections=[
            InsightSection(
                key="agreements",
                heading="What was agreed",
                bullets=[
                    InsightBullet(
                        text="Plan made", fact_ids=["F1"], candidate_ids=["C1"], module=None
                    )
                ],
            )
        ],
        review_flags=[],
    )
    input_data = {
        "session_id": "session",
        "source_version": "source",
        "segments": [
            {"id": "S1", "role": "client", "text": mood_text},
            {"id": "S2", "role": "client", "text": activity_text},
        ],
    }

    recovered, added = SessionInsightsService._recover_explicit_mood_commitment(result, input_data)

    assert added
    assert [candidate.type for candidate in recovered.action_candidates] == [
        "do_enjoyable_or_meaningful_activity",
        "record_mood",
    ]
    mood = recovered.action_candidates[1]
    assert isinstance(mood, RecordMoodCandidate)
    assert mood.id == "C2"
    assert mood.source_ids == ["S1"]
    assert mood.frequency == "each evening"
    assert mood.timing == "around eight"
    assert mood.what_to_record == ["mood", "energy"]
    SessionInsightsService._validate(recovered, input_data)


@pytest.mark.parametrize(
    ("role", "text"),
    [
        ("therapist", "I'll rate my mood each evening."),
        ("client", "I rated my mood yesterday."),
        ("client", "I might rate my mood each evening."),
        ("client", "I'll rate my mood if I have time."),
        ("client", "I won't rate my mood."),
        ("client", "I'll rate my feelings after each meeting."),
    ],
)
def test_mood_recovery_requires_clear_client_commitment(role: str, text: str) -> None:
    result = SessionInsightsResult(
        session_id="session",
        source_version="source",
        status="draft",
        coverage_note=None,
        primary_variant="P01",
        secondary_variant=None,
        selection_note="Reflective session",
        facts=[],
        action_candidates=[],
        sections=[],
        review_flags=[],
    )
    recovered, added = SessionInsightsService._recover_explicit_mood_commitment(
        result, {"segments": [{"id": "S1", "role": role, "text": text}]}
    )
    assert not added
    assert not recovered.action_candidates


def test_mood_recovery_ignores_later_retraction() -> None:
    result = SessionInsightsResult(
        session_id="session",
        source_version="source",
        status="draft",
        coverage_note=None,
        primary_variant="P01",
        secondary_variant=None,
        selection_note="Reflective session",
        facts=[],
        action_candidates=[],
        sections=[],
        review_flags=[],
    )
    recovered, added = SessionInsightsService._recover_explicit_mood_commitment(
        result,
        {
            "segments": [
                {"id": "S1", "role": "client", "text": "I'll rate my mood each evening."},
                {"id": "S2", "role": "client", "text": "I won't rate my mood after all."},
            ]
        },
    )
    assert not added
    assert not recovered.action_candidates


def test_insights_endpoint_recovers_omitted_mood_candidate(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient()
    with configured_client(recordings_dir, fake_openai) as client:
        recording = upload_recording(client)
        TranscriptStore(recordings_dir).save(
            CompletedTranscription(
                recording_id=UUID(recording["id"]),
                text="Synthetic session",
                turns=[
                    TranscriptTurn(
                        source_speaker="speaker_1",
                        role="therapist",
                        text="What would you like to try this week?",
                    ),
                    TranscriptTurn(
                        source_speaker="speaker_2",
                        role="client",
                        text="I'll rate my mood each evening around eight.",
                    ),
                ],
                languages=["en"],
                model="test-model",
                role_model="test-role-model",
                role_prompt_version="test-role-prompt",
                completed_at=datetime.now(UTC),
            )
        )
        response = client.post(f"/recordings/{recording['id']}/insights", json={})

    assert response.status_code == 200
    candidates = response.json()["result"]["action_candidates"]
    assert len(candidates) == 1
    assert candidates[0]["type"] == "record_mood"
    assert candidates[0]["source_ids"] == ["S2"]
    assert candidates[0]["frequency"] == "each evening"
