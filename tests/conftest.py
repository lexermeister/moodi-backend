from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings
from app.main import create_app


@pytest.fixture(autouse=True)
def disable_local_transcript_override(monkeypatch):
    # A developer's local fixture must not replace provider mocks in ordinary tests.
    monkeypatch.setenv("TRANSCRIPTION_FIXTURE_PATH", "")
    monkeypatch.setenv("ELEVENLABS_API_KEY", "")


@pytest.fixture
def recordings_dir(tmp_path: Path) -> Path:
    return tmp_path / "recordings"


@pytest.fixture
def client(recordings_dir: Path) -> Iterator[TestClient]:
    settings = Settings(recordings_dir=recordings_dir, max_upload_mb=1)
    with TestClient(create_app(settings)) as test_client:
        yield test_client


@pytest.fixture
def walk_session(monkeypatch):
    """Load the older fictional session, with its walk and its note, in place of Maya's week."""
    from tests.therapist_review_fixture import load_walk_session

    load_walk_session(monkeypatch.setattr)
