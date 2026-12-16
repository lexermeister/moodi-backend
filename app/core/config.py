from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    cors_allowed_origins: list[str] = Field(default_factory=list)
    demo_transcripts_enabled: bool = True
    workspace_origin: AnyHttpUrl | None = None
    workspace_web_dir: Path | None = None
    workspace_session_days: int = Field(default=7, ge=1, le=30)

    @field_validator("workspace_origin")
    @classmethod
    def valid_workspace_origin(cls, value: AnyHttpUrl | None) -> AnyHttpUrl | None:
        if value is not None and (
            value.path not in (None, "/")
            or value.query
            or value.fragment
            or value.username
            or value.password
            or (value.scheme != "https" and value.host not in {"localhost", "127.0.0.1", "[::1]"})
        ):
            raise ValueError("Use an HTTPS origin or a loopback URL for the workspace demo")
        return value

    transcription_fixture_path: Path | None = None

    @field_validator("transcription_fixture_path", mode="before")
    @classmethod
    def empty_fixture_disables_override(cls, value):
        return None if value == "" else value

    @property
    def fixture_path(self) -> Path | None:
        if self.transcription_fixture_path is None:
            return None
        if self.app_env != "development":
            raise ValueError("Transcript fixtures are only available in development")
        return (REPOSITORY_ROOT / self.transcription_fixture_path).resolve()

    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    recordings_dir: Path = Path("./data/recordings")
    max_upload_mb: int = Field(default=100, gt=0)
    openai_api_key: str | None = None
    openai_transcription_model: str = "gpt-4o-transcribe-diarize"
    openai_role_attribution_model: str = "gpt-4o-mini"
    openai_insights_model: str = "gpt-6-luna"
    openai_mood_preparation_model: str = "gpt-6-luna"
    mood_reminders_enabled: bool = False
    mood_reminder_test_token: SecretStr | None = None
    openai_insights_reasoning_effort: Literal["none", "low", "medium", "high", "xhigh", "max"] = (
        "none"
    )

    @property
    def recordings_path(self) -> Path:
        if self.recordings_dir.is_absolute():
            return self.recordings_dir.resolve()
        return (REPOSITORY_ROOT / self.recordings_dir).resolve()

    @property
    def demo_sources_enabled(self) -> bool:
        return self.demo_transcripts_enabled or self.workspace_origin is not None

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
