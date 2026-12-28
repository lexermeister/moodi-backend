import re
from typing import Any, Protocol

import httpx
from fastapi import FastAPI
from pydantic import SecretStr

from app.core.config import Settings
from app.main import create_app
from app.services.transcription import TranscriptionClient

TEST_ELEVENLABS_KEY = "test-elevenlabs-key"


def diarized_payload(*turns: tuple[str, str], language_code: str = "en") -> dict[str, Any]:
    words = []
    for speaker, text in turns:
        if words:
            words.append({"type": "spacing", "text": " "})
        for token in re.findall(r"\s+|\S+", text):
            if token.isspace():
                words.append({"type": "spacing", "text": token})
            else:
                words.append({"type": "word", "text": token, "speaker_id": speaker})
    return {
        "text": " ".join(text for _, text in turns),
        "words": words,
        "language_code": language_code,
    }


class FakeElevenLabs:
    def __init__(self, payload: dict[str, Any], *, status_code: int = 200) -> None:
        self.payload = payload
        self.status_code = status_code
        self.calls: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self.respond)

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request)
        return httpx.Response(
            self.status_code, json=self.payload, headers={"request-id": "elevenlabs-request-id"}
        )


class MockedOpenAIClient(TranscriptionClient, Protocol):
    elevenlabs: FakeElevenLabs


def create_app_with_mocked_transcription(
    settings: Settings,
    openai_client: MockedOpenAIClient,
    **kwargs: Any,
) -> FastAPI:
    return create_app(
        settings.model_copy(update={"elevenlabs_api_key": SecretStr(TEST_ELEVENLABS_KEY)}),
        transcription_client=openai_client,
        elevenlabs_transport=openai_client.elevenlabs.transport,
        **kwargs,
    )
