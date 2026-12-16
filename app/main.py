import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from starlette.datastructures import State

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
    workspace_sessions,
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
from app.services.workspace_web import WorkspaceWeb
from app.services.workspaces import WorkspaceRegistry

logger = get_logger("lifecycle")


def configure_workspace_services(
    state: State,
    settings: Settings,
    directory: Path,
    transcription_client: TranscriptionClient | None,
) -> None:
    storage = RecordingStorage(
        directory=directory,
        max_size_bytes=settings.max_upload_bytes,
    )
    storage.prepare()
    state.directory = directory
    state.recording_storage = storage
    transcript_store = TranscriptStore(directory)
    state.transcription_service = TranscriptionService(
        transcript_store=transcript_store,
        api_key=settings.openai_api_key,
        model=settings.openai_transcription_model,
        role_model=settings.openai_role_attribution_model,
        client=transcription_client,
        fixture_path=None if settings.workspace_origin else settings.fixture_path,
    )
    insights_generator = OpenAISessionInsightsGenerator(
        api_key=settings.openai_api_key,
        model=settings.openai_insights_model,
        reasoning_effort=settings.openai_insights_reasoning_effort,
        client=transcription_client,
    )
    state.session_insights_service = SessionInsightsService(
        directory=directory,
        transcript_store=transcript_store,
        generator=insights_generator,
        prompt_path=Path(__file__).resolve().parent / "prompts" / "session_insights_v0_6.txt",
        todo_wording_generator=OpenAITodoWordingGenerator(
            api_key=settings.openai_api_key,
            model=settings.openai_insights_model,
            reasoning_effort="none",
            client=transcription_client,
        ),
        todo_wording_prompt_path=Path(__file__).resolve().parent
        / "prompts"
        / "todo_wording_v1.txt",
    )
    state.session_insights_review_service = SessionInsightsReviewService(
        directory=directory,
        insights_service=state.session_insights_service,
    )
    action_service = ActionService(
        directory=directory,
        insights_service=state.session_insights_service,
    )
    state.action_service = action_service
    state.activity_attempt_service = ActivityAttemptService(directory, action_service)
    state.practice_attempt_service = PracticeAttemptService(directory, action_service)
    state.pre_session_insights_service = PreSessionInsightsService(
        storage,
        state.session_insights_review_service,
        action_service,
        state.activity_attempt_service,
        state.practice_attempt_service,
        OpenAIPreSessionGenerator(
            api_key=settings.openai_api_key,
            model=settings.openai_insights_model,
            reasoning_effort=settings.openai_insights_reasoning_effort,
            client=transcription_client,
        ),
        include_demo=settings.workspace_origin is not None,
    )
    state.mood_preparation_service = MoodPreparationService(
        action_service,
        state.session_insights_review_service,
        state.activity_attempt_service,
        state.practice_attempt_service,
        OpenAIMoodPreparationGenerator(
            settings.openai_api_key,
            settings.openai_mood_preparation_model,
            transcription_client,
        ),
    )
    reminder_service = MoodReminderService(
        action_service,
        state.mood_preparation_service,
        enabled=settings.mood_reminders_enabled,
    )
    state.mood_reminder_service = reminder_service


def create_app(
    settings: Settings | None = None,
    transcription_client: TranscriptionClient | None = None,
) -> FastAPI:
    application_settings = settings or get_settings()
    configure_logging(application_settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.settings = application_settings
        if application_settings.workspace_origin:
            registry = WorkspaceRegistry(
                application_settings.recordings_path,
                application_settings.workspace_session_days * 86400,
                lambda state, directory: configure_workspace_services(
                    state, application_settings, directory, transcription_client
                ),
            )
            application.state.workspace_registry = registry
            stop = asyncio.Event()
            worker = asyncio.create_task(
                registry.watch(stop, application_settings.mood_reminders_enabled)
            )
            try:
                yield
            finally:
                stop.set()
                await worker
            return

        configure_workspace_services(
            application.state,
            application_settings,
            application_settings.recordings_path,
            transcription_client,
        )
        reminder_service = application.state.mood_reminder_service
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
    workspace_mode = application_settings.workspace_origin is not None
    if application_settings.cors_allowed_origins and not workspace_mode:
        application.add_middleware(
            CORSMiddleware,
            allow_origins=application_settings.cors_allowed_origins,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Content-Type"],
        )
    application.include_router(health.router)
    routes = APIRouter()
    for router in (
        recordings.router,
        transcriptions.router,
        session_insights.router,
        session_insights_review.router,
        actions.router,
        mood_reminders.router,
        activity_attempts.router,
        practice_attempts.router,
        pre_session_insights.router,
    ):
        routes.include_router(router)
    if workspace_mode:

        @application.middleware("http")
        async def prevent_workspace_response_caching(request: Request, call_next):
            response = await call_next(request)
            if request.url.path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
            return response

        routes.include_router(demo_transcripts.router)
        application.include_router(workspace_sessions.router, prefix="/api")
        application.include_router(
            routes, prefix="/api", dependencies=[Depends(workspace_sessions.use_workspace)]
        )
        if application_settings.workspace_web_dir:
            web_dir = application_settings.workspace_web_dir.resolve()
            data_dir = application_settings.recordings_path
            if data_dir.is_relative_to(web_dir) or web_dir.is_relative_to(data_dir):
                raise ValueError(
                    "Workspace web assets and workspace data need separate directories"
                )
            if not (web_dir / "index.html").is_file():
                raise ValueError("Workspace web directory must contain the Expo export")
            application.mount("/", WorkspaceWeb(directory=web_dir, html=True))
    else:
        application.include_router(routes)
        application.include_router(demo_reset.router)
        if application_settings.demo_transcripts_enabled:
            application.include_router(demo_transcripts.router)
    return application


app = create_app()
