import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import (
    actions,
    activity_attempts,
    demo_reset,
    demo_transcripts,
    health,
    mood_reminders,
    practice_attempts,
    pre_session_insights,
    recordings,
    session_insights,
    session_insights_review,
    transcriptions,
)
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.services.actions import ActionService
from app.services.activity_attempts import ActivityAttemptService
from app.services.mood_preparation import MoodPreparationService
from app.services.mood_reminders import MoodReminderService
from app.services.practice_attempts import PracticeAttemptService
from app.services.pre_session_insights import PreSessionInsightsService
from app.services.recording_storage import RecordingStorage
from app.services.session_insights import SessionInsightsService
from app.services.session_insights_review import SessionInsightsReviewService
from app.services.transcript_store import TranscriptStore
from app.services.transcription import (
    OpenAIMoodPreparationGenerator,
    OpenAIPreSessionGenerator,
    OpenAISessionInsightsGenerator,
    OpenAITodoWordingGenerator,
    TranscriptionClient,
    TranscriptionService,
)

logger = get_logger("lifecycle")


def create_app(
    settings: Settings | None = None,
    transcription_client: TranscriptionClient | None = None,
) -> FastAPI:
    application_settings = settings or get_settings()
    configure_logging(application_settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.settings = application_settings
        storage = RecordingStorage(
            directory=application_settings.recordings_path,
            max_size_bytes=application_settings.max_upload_bytes,
        )
        storage.prepare()
        application.state.recording_storage = storage
        transcript_store = TranscriptStore(application_settings.recordings_path)
        application.state.transcription_service = TranscriptionService(
            transcript_store=transcript_store,
            api_key=application_settings.openai_api_key,
            model=application_settings.openai_transcription_model,
            role_model=application_settings.openai_role_attribution_model,
            client=transcription_client,
            fixture_path=application_settings.fixture_path,
        )
        insights_generator = OpenAISessionInsightsGenerator(
            api_key=application_settings.openai_api_key,
            model=application_settings.openai_insights_model,
            reasoning_effort=application_settings.openai_insights_reasoning_effort,
            client=transcription_client,
        )
        application.state.session_insights_service = SessionInsightsService(
            directory=application_settings.recordings_path,
            transcript_store=transcript_store,
            generator=insights_generator,
            prompt_path=Path(__file__).resolve().parent / "prompts" / "session_insights_v0_6.txt",
            todo_wording_generator=OpenAITodoWordingGenerator(
                api_key=application_settings.openai_api_key,
                model=application_settings.openai_insights_model,
                reasoning_effort="none",
                client=transcription_client,
            ),
            todo_wording_prompt_path=Path(__file__).resolve().parent
            / "prompts"
            / "todo_wording_v1.txt",
        )
        application.state.session_insights_review_service = SessionInsightsReviewService(
            directory=application_settings.recordings_path,
            insights_service=application.state.session_insights_service,
        )
        action_service = ActionService(
            directory=application_settings.recordings_path,
            insights_service=application.state.session_insights_service,
        )
        application.state.action_service = action_service
        application.state.activity_attempt_service = ActivityAttemptService(
            application_settings.recordings_path, action_service
        )
        application.state.practice_attempt_service = PracticeAttemptService(
            application_settings.recordings_path, action_service
        )
        application.state.pre_session_insights_service = PreSessionInsightsService(
            storage,
            application.state.session_insights_review_service,
            action_service,
            application.state.activity_attempt_service,
            application.state.practice_attempt_service,
            OpenAIPreSessionGenerator(
                api_key=application_settings.openai_api_key,
                model=application_settings.openai_insights_model,
                reasoning_effort=application_settings.openai_insights_reasoning_effort,
                client=transcription_client,
            ),
        )
        application.state.mood_preparation_service = MoodPreparationService(
            action_service,
            application.state.session_insights_review_service,
            application.state.activity_attempt_service,
            application.state.practice_attempt_service,
            OpenAIMoodPreparationGenerator(
                application_settings.openai_api_key,
                application_settings.openai_mood_preparation_model,
                transcription_client,
            ),
        )
        reminder_service = MoodReminderService(
            action_service,
            application.state.mood_preparation_service,
            enabled=application_settings.mood_reminders_enabled,
        )
        application.state.mood_reminder_service = reminder_service
        stop_reminders = asyncio.Event()
        reminder_worker = (
            asyncio.create_task(reminder_service.watch(stop_reminders))
            if reminder_service.enabled
            else None
        )
        logger.info(
            "Moodi backend started and is ready to accept requests. | event=application_started "
            "app_env=%s recordings_dir=%s max_upload_mb=%s transcription_model=%s "
            "role_attribution_model=%s insights_model=%s insights_reasoning_effort=%s "
            "openai_configured=%s",
            application_settings.app_env,
            application_settings.recordings_path,
            application_settings.max_upload_mb,
            application_settings.openai_transcription_model,
            application_settings.openai_role_attribution_model,
            application_settings.openai_insights_model,
            application_settings.openai_insights_reasoning_effort,
            bool(application_settings.openai_api_key),
        )
        try:
            yield
        finally:
            if reminder_worker is not None:
                stop_reminders.set()
                await reminder_worker
            logger.info("Moodi backend shut down. | event=application_stopped")

    application = FastAPI(title="Moodi API", lifespan=lifespan)
    if application_settings.cors_allowed_origins:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=application_settings.cors_allowed_origins,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Content-Type"],
        )
    application.include_router(health.router)
    application.include_router(recordings.router)
    application.include_router(transcriptions.router)
    application.include_router(session_insights.router)
    application.include_router(session_insights_review.router)
    application.include_router(actions.router)
    application.include_router(mood_reminders.router)
    application.include_router(activity_attempts.router)
    application.include_router(practice_attempts.router)
    application.include_router(pre_session_insights.router)
    application.include_router(demo_reset.router)
    if application_settings.demo_transcripts_enabled:
        application.include_router(demo_transcripts.router)
    return application


app = create_app()
