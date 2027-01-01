import json
from collections.abc import Iterator
from datetime import UTC, datetime
from email import policy
from email.parser import BytesParser
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app
from app.services.transcript_store import CompletedTranscription, TranscriptStore, TranscriptTurn
from app.services.transcription import MAX_TRANSCRIPTION_FILE_BYTES, RoleAttributionDecision
from tests.elevenlabs_fixture import (
    TEST_ELEVENLABS_KEY,
    FakeElevenLabs,
    create_app_with_mocked_transcription,
    diarized_payload,
)


class FakeResponses:
    def __init__(
        self,
        therapist_speaker: str = "speaker_1",
        error: Exception | None = None,
        output_parsed: Any | None = None,
    ) -> None:
        self.therapist_speaker = therapist_speaker
        self.error = error
        self.output_parsed = output_parsed
        self.calls: list[dict[str, Any]] = []

    def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        parsed = self.output_parsed
        if parsed is None:
            parsed = RoleAttributionDecision(therapist_speaker=self.therapist_speaker)
        return SimpleNamespace(output_parsed=parsed, _request_id="role-request-id")


class FakeOpenAIClient:
    def __init__(
        self,
        role_error: Exception | None = None,
        therapist_speaker: str = "speaker_1",
        elevenlabs: FakeElevenLabs | None = None,
    ) -> None:
        self.elevenlabs = (
            elevenlabs
            if elevenlabs is not None
            else FakeElevenLabs(
                diarized_payload(
                    ("provider-a", "How have you been feeling?"),
                    ("provider-a", "This week?"),
                    ("provider-b", "I've been feeling anxious."),
                    ("provider-a", "When did it start?"),
                )
            )
        )
        self.responses = FakeResponses(therapist_speaker=therapist_speaker, error=role_error)


@pytest.fixture
def fake_openai() -> FakeOpenAIClient:
    return FakeOpenAIClient()


@pytest.fixture
def transcription_client(
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> Iterator[TestClient]:
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
        openai_role_attribution_model="gpt-4o-mini",
    )
    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as test_client:
        yield test_client


def upload_recording(client: TestClient, filename: str = "voice.m4a") -> dict[str, Any]:
    content_type = "audio/aac" if filename.endswith(".aac") else "audio/mp4"
    response = client.post(
        "/recordings",
        files={"file": (filename, b"audio test bytes", content_type)},
    )
    assert response.status_code == 201
    return response.json()


def test_transcription_returns_and_saves_completed_transcript(
    transcription_client: TestClient,
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording = upload_recording(transcription_client)

    response = transcription_client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 200
    payload = response.json()
    assert payload["recording_id"] == recording["id"]
    assert payload["text"] == (
        "How have you been feeling? This week? I've been feeling anxious. When did it start?"
    )
    assert payload["turns"] == [
        {"role": "therapist", "text": "How have you been feeling? This week?"},
        {"role": "client", "text": "I've been feeling anxious."},
        {"role": "therapist", "text": "When did it start?"},
    ]
    assert payload["languages"] == [{"code": "en"}]
    assert payload["model"] == "scribe_v3"
    assert payload["role_model"] == "gpt-4o-mini"
    assert payload["role_prompt_version"] == "v1"
    assert payload["status"] == "completed"

    transcript_path = recordings_dir / f"{recording['id']}.transcript.json"
    saved = json.loads(transcript_path.read_text(encoding="utf-8"))
    assert saved == {
        **payload,
        "turns": [
            {
                "speaker": "speaker_1",
                "role": "therapist",
                "text": "How have you been feeling? This week?",
            },
            {
                "speaker": "speaker_2",
                "role": "client",
                "text": "I've been feeling anxious.",
            },
            {
                "speaker": "speaker_1",
                "role": "therapist",
                "text": "When did it start?",
            },
        ],
    }

    assert len(fake_openai.elevenlabs.calls) == 1
    request = fake_openai.elevenlabs.calls[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.elevenlabs.io/v1/speech-to-text"
    assert request.headers["xi-api-key"] == TEST_ELEVENLABS_KEY
    content_type = request.headers["content-type"]
    message = BytesParser(policy=policy.default).parsebytes(
        f"Content-Type: {content_type}\r\n\r\n".encode() + request.content
    )
    fields = {
        part.get_param("name", header="content-disposition"): part for part in message.iter_parts()
    }
    assert fields["file"].get_filename() == recording["filename"]
    assert fields.pop("file").get_payload(decode=True) == b"audio test bytes"
    assert {name: part.get_content() for name, part in fields.items()} == {
        "model_id": "scribe_v3",
        "diarize": "true",
        "tag_audio_events": "false",
        "timestamps_granularity": "word",
    }

    assert len(fake_openai.responses.calls) == 1
    role_call = fake_openai.responses.calls[0]
    assert role_call["model"] == "gpt-4o-mini"
    assert role_call["text_format"] is RoleAttributionDecision
    assert role_call["store"] is False
    assert "How have you been feeling? This week?" in role_call["input"][1]["content"]


def test_role_attribution_can_assign_second_speaker_as_therapist(
    recordings_dir: Path,
) -> None:
    fake_openai = FakeOpenAIClient(therapist_speaker="speaker_2")
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 200
    assert response.json()["turns"] == [
        {"role": "client", "text": "How have you been feeling? This week?"},
        {"role": "therapist", "text": "I've been feeling anxious."},
        {"role": "client", "text": "When did it start?"},
    ]


def test_ambiguous_role_attribution_does_not_save_completed_transcript(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(therapist_speaker="ambiguous")
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 422
    assert response.json() == {"detail": "Could not determine client and therapist roles"}
    assert (recordings_dir / recording["filename"]).exists()
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert len(fake_openai.responses.calls) == 1
    assert "role_attribution_ambiguous" in caplog.text


def test_role_attribution_failure_does_not_expose_provider_details(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(role_error=RuntimeError("sensitive role provider failure"))
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not assign transcript roles"}
    assert (recordings_dir / recording["filename"]).exists()
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert "role_attribution_provider_failed" in caplog.text
    assert "provider_error_type=RuntimeError" in caplog.text
    assert "sensitive role provider failure" not in caplog.text


def test_transcription_rejects_unknown_recording(
    transcription_client: TestClient,
    fake_openai: FakeOpenAIClient,
) -> None:
    response = transcription_client.post(f"/recordings/{uuid4()}/transcription")

    assert response.status_code == 404
    assert fake_openai.elevenlabs.calls == []
    assert fake_openai.responses.calls == []


def test_transcription_rejects_invalid_recording_id(transcription_client: TestClient) -> None:
    response = transcription_client.post("/recordings/../../etc/passwd/transcription")

    assert response.status_code in {404, 422}


def test_transcription_rejects_oversized_recording_before_contacting_elevenlabs(
    transcription_client: TestClient,
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording_id = uuid4()
    recording_path = recordings_dir / f"{recording_id}.wav"
    with recording_path.open("wb") as recording:
        recording.truncate(MAX_TRANSCRIPTION_FILE_BYTES + 1)

    response = transcription_client.post(f"/recordings/{recording_id}/transcription")

    assert response.status_code == 413
    assert recording_path.exists()
    assert fake_openai.elevenlabs.calls == []
    assert fake_openai.responses.calls == []
    assert not (recordings_dir / f"{recording_id}.transcript.json").exists()


def test_transcription_rejects_raw_aac_before_contacting_elevenlabs(
    transcription_client: TestClient,
    recordings_dir: Path,
    fake_openai: FakeOpenAIClient,
) -> None:
    recording = upload_recording(transcription_client, filename="voice.aac")

    response = transcription_client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 415
    assert (recordings_dir / recording["filename"]).exists()
    assert fake_openai.elevenlabs.calls == []
    assert fake_openai.responses.calls == []


def test_elevenlabs_failure_preserves_recording_and_does_not_save_transcript(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(
        elevenlabs=FakeElevenLabs({"detail": "provider unavailable"}, status_code=429)
    )
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not transcribe recording"}
    assert (recordings_dir / recording["filename"]).exists()
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert fake_openai.responses.calls == []

    logs = caplog.text
    assert "transcription_provider_failed" in logs
    assert recording["id"] in logs
    assert "provider_error_type=HTTPStatusError" in logs
    assert "status_code=429" in logs
    assert "request_id=elevenlabs-request-id" in logs
    assert TEST_ELEVENLABS_KEY not in logs
    assert "provider unavailable" not in logs
    assert "test-key" not in logs


def test_malformed_elevenlabs_response_returns_safe_error(
    recordings_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake_openai = FakeOpenAIClient(elevenlabs=FakeElevenLabs({"detail": "private provider data"}))
    settings = Settings(recordings_dir=recordings_dir)
    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 502
    assert response.json() == {"detail": "Could not transcribe recording"}
    assert "private provider data" not in caplog.text
    assert fake_openai.responses.calls == []
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()


def test_no_speech_returns_validation_response_and_does_not_save_transcript(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(elevenlabs=FakeElevenLabs({"text": "   ", "words": []}))
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 422
    assert response.json() == {"detail": "No speech was detected in the recording"}
    assert (recordings_dir / recording["filename"]).exists()
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert "reason=no_speech" in caplog.text
    assert "transcription_provider_failed" not in caplog.text
    assert fake_openai.responses.calls == []


def test_transcription_ignores_audio_events(
    recordings_dir: Path,
) -> None:
    payload = diarized_payload(
        ("provider-a", "How have you been feeling?"),
        ("provider-b", "I've been anxious."),
    )
    payload["words"].insert(0, {"type": "audio_event", "text": "(music)", "speaker_id": "other"})
    payload["words"].append({"type": "audio_event", "text": "(laughs)"})
    fake_openai = FakeOpenAIClient(elevenlabs=FakeElevenLabs(payload))
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 200
    assert response.json()["turns"] == [
        {"role": "therapist", "text": "How have you been feeling?"},
        {"role": "client", "text": "I've been anxious."},
    ]
    assert len(fake_openai.responses.calls) == 1


def test_only_audio_events_are_reported_as_no_speech(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(
        elevenlabs=FakeElevenLabs(
            {"text": "(music)", "words": [{"type": "audio_event", "text": "(music)"}]}
        )
    )
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 422
    assert response.json() == {"detail": "No speech was detected in the recording"}
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert "reason=no_speech" in caplog.text
    assert fake_openai.responses.calls == []


def test_transcription_rejects_response_without_speaker_segments(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake_openai = FakeOpenAIClient(
        elevenlabs=FakeElevenLabs({"text": "There is speech.", "words": []})
    )
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 422
    assert response.json() == {"detail": "Transcription did not include speaker labels"}
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert "reason=missing_speaker_segments" in caplog.text
    assert fake_openai.responses.calls == []


def test_transcription_rejects_segment_without_speaker_label(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = diarized_payload(("provider-a", "Hello."), ("provider-b", "Hi."))
    del payload["words"][-1]["speaker_id"]
    fake_openai = FakeOpenAIClient(elevenlabs=FakeElevenLabs(payload))
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 422
    assert response.json() == {"detail": "A transcript segment did not include a speaker label"}
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert "reason=missing_speaker_label" in caplog.text
    assert fake_openai.responses.calls == []


def test_single_speaker_is_treated_as_client_without_openai_key(
    recordings_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    payload = diarized_payload(
        ("provider-a", "I want to capture a thought."), ("provider-a", "I felt calmer today.")
    )
    fake_elevenlabs = FakeElevenLabs(payload)
    settings = Settings(
        recordings_dir=recordings_dir,
        openai_api_key=None,
        elevenlabs_api_key=TEST_ELEVENLABS_KEY,
    )

    with TestClient(create_app(settings, elevenlabs_transport=fake_elevenlabs.transport)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 200
    assert response.json()["turns"] == [
        {"role": "client", "text": "I want to capture a thought. I felt calmer today."}
    ]
    assert response.json()["role_model"] is None
    assert response.json()["role_prompt_version"] is None
    saved = json.loads(
        (recordings_dir / f"{recording['id']}.transcript.json").read_text(encoding="utf-8")
    )
    assert saved["turns"] == [
        {
            "speaker": "speaker_1",
            "role": "client",
            "text": "I want to capture a thought. I felt calmer today.",
        }
    ]
    assert len(fake_elevenlabs.calls) == 1
    assert "reason=single_speaker" in caplog.text


def test_transcription_rejects_more_than_two_speakers(
    recordings_dir: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    payload = diarized_payload(
        ("provider-a", "First."), ("provider-b", "Second."), ("provider-c", "Third.")
    )
    fake_openai = FakeOpenAIClient(elevenlabs=FakeElevenLabs(payload))
    settings = Settings(
        recordings_dir=recordings_dir,
        max_upload_mb=30,
        openai_api_key="test-key",
    )

    with TestClient(create_app_with_mocked_transcription(settings, fake_openai)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 422
    assert response.json() == {"detail": "Transcription cannot contain more than two speakers"}
    assert not (recordings_dir / f"{recording['id']}.transcript.json").exists()
    assert "reason=unexpected_speaker_count" in caplog.text
    assert fake_openai.responses.calls == []


def test_transcription_requires_api_key(recordings_dir: Path) -> None:
    settings = Settings(recordings_dir=recordings_dir, max_upload_mb=30, elevenlabs_api_key=None)

    with TestClient(create_app(settings)) as client:
        recording = upload_recording(client)
        response = client.post(f"/recordings/{recording['id']}/transcription")

    assert response.status_code == 503
    assert response.json() == {"detail": "ElevenLabs transcription is not configured"}


def test_previously_saved_single_speaker_transcript_is_reused_without_provider_keys(
    recordings_dir: Path,
) -> None:
    settings = Settings(recordings_dir=recordings_dir, elevenlabs_api_key=None, openai_api_key=None)
    with TestClient(create_app(settings)) as client:
        recording = upload_recording(client)
        recording_id = UUID(recording["id"])
        text = "I felt calmer today."
        TranscriptStore(recordings_dir).save(
            CompletedTranscription(
                recording_id=recording_id,
                text=text,
                turns=[TranscriptTurn(source_speaker="speaker_1", role="client", text=text)],
                languages=[],
                model="gpt-4o-transcribe-diarize",
                role_model=None,
                role_prompt_version=None,
                completed_at=datetime.now(UTC),
            )
        )
        response = client.post(f"/recordings/{recording_id}/transcription")

    assert response.status_code == 200
    assert response.json()["model"] == "gpt-4o-transcribe-diarize"
    assert response.json()["turns"] == [{"role": "client", "text": text}]


def test_recording_lookup_uses_uuid_inside_storage_directory(
    transcription_client: TestClient,
    recordings_dir: Path,
) -> None:
    recording = upload_recording(transcription_client)
    recording_id = UUID(recording["id"])

    response = transcription_client.post(f"/recordings/{recording_id}/transcription")

    assert response.status_code == 200
    assert (recordings_dir / f"{recording_id}.transcript.json").is_file()
