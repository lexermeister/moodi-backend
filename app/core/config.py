from functools import lru_cache
from pathlib import Path
from typing import Literal, Self
from uuid import UUID

from pydantic import AnyHttpUrl, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]

type ReasoningEffort = Literal["none", "low", "medium", "high", "xhigh", "max"]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=REPOSITORY_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    app_env: str = "development"
    cors_allowed_origins: list[str] = Field(default_factory=list)
    demo_transcripts_enabled: bool = True
    workspace_origin: AnyHttpUrl | None = None
    workspace_web_dir: Path | None = None
    agent_inspector_enabled: bool = False
    wave_agent_enabled: bool = False
    therapist_review_demo_enabled: bool = False
    workspace_session_days: int = Field(default=7, ge=1, le=30)

    private_mode: bool = False
    private_data_dir: Path | None = None
    private_user_ids: frozenset[UUID] = frozenset()
    supabase_url: AnyHttpUrl | None = None
    supabase_publishable_key: str | None = None

    @model_validator(mode="after")
    def validate_private_target(self) -> Self:
        if not self.private_mode:
            if any(
                (
                    self.private_data_dir,
                    self.private_user_ids,
                    self.supabase_url,
                    self.supabase_publishable_key,
                )
            ):
                raise ValueError("Private account settings require PRIVATE_MODE=true")
            return self
        url = self.supabase_url
        if (
            not self.private_data_dir
            or not self.private_data_dir.is_absolute()
            or not self.private_user_ids
            or not url
            or url.scheme != "https"
            or url.path not in (None, "/")
            or url.query
            or url.fragment
            or url.username
            or url.password
            or not (self.supabase_publishable_key or "").startswith("sb_publishable_")
        ):
            raise ValueError(
                "Configure private storage, invited UUIDs and a Supabase HTTPS project"
            )
        if (
            self.workspace_origin
            or self.workspace_web_dir
            or self.transcription_fixture_path
            or self.cors_allowed_origins
            or self.mood_reminder_test_token
        ):
            raise ValueError(
                "Private mode cannot use guest, fixture, CORS or reminder test settings"
            )
        return self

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
    elevenlabs_api_key: SecretStr | None = None
    elevenlabs_transcription_model: str = "scribe_v3"
    openai_api_key: str | None = None
    openai_role_attribution_model: str = "gpt-4o-mini"
    openai_insights_model: str = "gpt-6-luna"
    openai_mood_preparation_model: str = "gpt-6-luna"
    mood_reminders_enabled: bool = False
    contextual_reminders_enabled: bool = False
    ios_push_enabled: bool = False
    expo_push_access_token: SecretStr | None = None
    mood_reminder_test_token: SecretStr | None = None
    openai_insights_reasoning_effort: ReasoningEffort = "none"
    # Wave uses the two settings above unless it is given its own.
    openai_wave_model: str | None = None
    openai_wave_reasoning_effort: ReasoningEffort | None = None

    @property
    def recordings_path(self) -> Path:
        if self.recordings_dir.is_absolute():
            return self.recordings_dir.resolve()
        return (REPOSITORY_ROOT / self.recordings_dir).resolve()

    @property
    def wave_available(self) -> bool:
        # Guest and private requests are scoped by their existing authentication.
        # Never expose the conversational agent on an unscoped production API.
        inspector = self.workspace_origin is not None and self.agent_inspector_enabled
        scoped_or_local = (
            self.private_mode or self.workspace_origin is not None or self.app_env == "development"
        )
        return inspector or (self.wave_agent_enabled and scoped_or_local)

    @property
    def therapist_review_enabled(self) -> bool:
        return (
            self.therapist_review_demo_enabled
            and self.workspace_origin is not None
            and not self.private_mode
        )

    @property
    def demo_sources_enabled(self) -> bool:
        return not self.private_mode and (
            self.demo_transcripts_enabled or self.workspace_origin is not None
        )

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
