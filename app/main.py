import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import RLock

import httpx
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import State

from app.api import (
    actions,
    activity_attempts,
    agent,
    demo_cycle,
    demo_reset,
    demo_transcripts,
    health,
    journey_notes,
    mood_reminders,
    next_session,
    practice_attempts,
    pre_session_insights,
    pre_session_shares,
    private_history,
    recordings,
    reminders,
    session_insights,
    session_insights_review,
    therapist_reviews,
    transcriptions,
    wave,
    workspace_sessions,
)
from app.core.config import Settings, get_settings
from app.core.logging import configure_logging, get_logger
from app.services.actions import ActionService
from app.services.activity_attempts import ActivityAttemptService
from app.services.agent_runner import AgentRunner
from app.services.agent_tools import ReviewTools
from app.services.demo_clock import DemoClock
from app.services.demo_cycle import DemoCycle
from app.services.demo_report_links import DemoReportLinks
from app.services.expo_push import ExpoPush
from app.services.journey_notes import JourneyNoteService
from app.services.mood_preparation import MoodPreparationService
from app.services.mood_reminders import MoodReminderService
from app.services.next_session_offers import NextSessionOffers
from app.services.practice_attempts import PracticeAttemptService
from app.services.pre_session_insights import PreSessionInsightsService
from app.services.pre_session_shares import PreSessionShares
from app.services.private_accounts import MARKER, PrivateAccounts, reject_private_storage
from app.services.private_history import PrivateHistory
from app.services.push_reminders import PushReminders
from app.services.recording_storage import RecordingStorage
from app.services.recurring_reminders import RecurringReminderService
from app.services.reminder_context import ReminderContextService
from app.services.reminder_scheduler import ReminderScheduler
from app.services.session_insights import SessionInsightsService
from app.services.session_insights_review import SessionInsightsReviewService
from app.services.session_reminders import SessionReminderService
from app.services.therapist_reviews import TherapistReviews
from app.services.todo_reminders import TodoReminderService
from app.services.transcript_store import TranscriptStore
from app.services.transcription import (
    OpenAIMoodPreparationGenerator,
    OpenAIPreSessionGenerator,
    OpenAIReportNoteSummarizer,
    OpenAIReviewPlanner,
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
    elevenlabs_transport: httpx.BaseTransport | None = None,
) -> None:
    storage = RecordingStorage(
        directory=directory,
        max_size_bytes=settings.max_upload_bytes,
    )
    storage.prepare()
    state.directory = directory
    # Only a guest demo workspace can move its own time. Everyone else reads the real clock.
    guest_demo = settings.workspace_origin is not None and not settings.private_mode
    state.demo_clock = DemoClock(directory) if guest_demo else None
    now = state.demo_clock.now if state.demo_clock else None
    content_lock = RLock() if settings.therapist_review_enabled else None
    state.therapist_review_content_lock = content_lock
    if settings.private_mode:
        state.history = PrivateHistory(storage)
    state.recording_storage = storage
    transcript_store = TranscriptStore(directory)
    state.transcription_service = TranscriptionService(
        transcript_store=transcript_store,
        openai_api_key=settings.openai_api_key,
        elevenlabs_api_key=settings.elevenlabs_api_key,
        model=settings.elevenlabs_transcription_model,
        role_model=settings.openai_role_attribution_model,
        client=transcription_client,
        fixture_path=None if settings.workspace_origin else settings.fixture_path,
        elevenlabs_transport=elevenlabs_transport,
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
        content_lock=content_lock,
    )
    state.session_insights_review_service = SessionInsightsReviewService(
        directory=directory,
        insights_service=state.session_insights_service,
        content_lock=content_lock,
    )
    state.next_session_offers = NextSessionOffers(directory, state.session_insights_review_service)
    action_service = ActionService(
        directory=directory,
        insights_service=state.session_insights_service,
        content_lock=content_lock,
        now=now,
    )
    state.action_service = action_service
    if settings.wave_available:
        state.agent_runner = AgentRunner(
            directory,
            ReviewTools(action_service, state.session_insights_review_service),
            OpenAIReviewPlanner(
                settings.openai_api_key,
                settings.openai_insights_model,
                settings.openai_insights_reasoning_effort,
                transcription_client,
                wave_model=settings.openai_wave_model,
                wave_reasoning_effort=settings.openai_wave_reasoning_effort,
            ),
        )
    report_note_summarizer = OpenAIReportNoteSummarizer(
        settings.openai_api_key,
        settings.openai_mood_preparation_model,
        "none",
        transcription_client,
    )
    state.activity_attempt_service = ActivityAttemptService(
        directory, action_service, report_note_summarizer.summarize, now
    )
    state.practice_attempt_service = PracticeAttemptService(
        directory, action_service, report_note_summarizer.summarize, now
    )
    state.journey_note_service = JourneyNoteService(directory, now)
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
        include_demo=settings.demo_sources_enabled,
        now=now,
    )
    mood_generator = OpenAIMoodPreparationGenerator(
        settings.openai_api_key,
        settings.openai_mood_preparation_model,
        transcription_client,
    )
    state.mood_preparation_service = MoodPreparationService(
        action_service,
        state.session_insights_review_service,
        state.activity_attempt_service,
        state.practice_attempt_service,
        mood_generator,
        now,
    )
    reminder_service = MoodReminderService(
        action_service,
        state.mood_preparation_service,
        enabled=settings.mood_reminders_enabled,
        now=now,
    )
    state.mood_reminder_service = reminder_service
    reminder_context = ReminderContextService(
        action_service,
        state.session_insights_review_service,
        mood_generator,
        enabled=settings.contextual_reminders_enabled,
    )
    state.reminder_context_service = reminder_context
    state.todo_reminder_service = TodoReminderService(
        action_service, reminder_context, enabled=settings.mood_reminders_enabled, now=now
    )
    state.recurring_reminder_service = RecurringReminderService(
        action_service,
        state.activity_attempt_service,
        state.practice_attempt_service,
        reminder_context,
        enabled=settings.mood_reminders_enabled,
        now=now,
    )
    state.session_reminder_service = SessionReminderService(
        action_service, reminder_context, enabled=settings.mood_reminders_enabled, now=now
    )
    private_root = settings.private_data_dir
    push_root = private_root if private_root else action_service.root
    state.push_reminders = PushReminders(
        push_root / "reminder-push.sqlite3",
        str(directory),
        ExpoPush(settings.expo_push_access_token),
        reminder_service,
        state.todo_reminder_service,
        state.recurring_reminder_service,
        state.session_reminder_service,
        enabled=settings.ios_push_enabled
        and settings.mood_reminders_enabled
        and (
            settings.private_mode
            or (settings.workspace_origin is None and settings.app_env == "development")
        ),
    )
    state.reminder_scheduler = ReminderScheduler(
        reminder_service,
        state.todo_reminder_service,
        state.recurring_reminder_service,
        state.session_reminder_service,
        after_tick=state.push_reminders.tick,
    )
    state.demo_cycle = DemoCycle(state, state.demo_clock) if state.demo_clock else None


def create_app(
    settings: Settings | None = None,
    transcription_client: TranscriptionClient | None = None,
    *,
    auth_transport: httpx.AsyncBaseTransport | None = None,
    elevenlabs_transport: httpx.BaseTransport | None = None,
) -> FastAPI:
    application_settings = settings or get_settings()
    configure_logging(application_settings.log_level)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        application.state.settings = application_settings
        if application_settings.private_mode:
            async with httpx.AsyncClient(
                base_url=str(application_settings.supabase_url),
                headers={"apikey": str(application_settings.supabase_publishable_key)},
                timeout=5,
                trust_env=False,
                transport=auth_transport,
            ) as auth:
                accounts = PrivateAccounts(
                    application_settings,
                    auth,
                    lambda state, directory: configure_workspace_services(
                        state,
                        application_settings,
                        directory,
                        transcription_client,
                        elevenlabs_transport,
                    ),
                )
                application.state.accounts = accounts
                stop_reminders = asyncio.Event()
                worker = (
                    asyncio.create_task(accounts.watch_reminders(stop_reminders))
                    if application_settings.mood_reminders_enabled
                    else None
                )
                try:
                    yield
                finally:
                    if worker is not None:
                        stop_reminders.set()
                        await worker
            return

        reject_private_storage(application_settings.recordings_path)
        if application_settings.workspace_origin:
            registry = WorkspaceRegistry(
                application_settings.recordings_path,
                application_settings.workspace_session_days * 86400,
                lambda state, directory: configure_workspace_services(
                    state,
                    application_settings,
                    directory,
                    transcription_client,
                    elevenlabs_transport,
                ),
            )
            application.state.workspace_registry = registry
            if application_settings.therapist_review_enabled:
                application.state.therapist_reviews = TherapistReviews(registry)
                application.state.pre_session_shares = PreSessionShares(registry)
                application.state.demo_report_links = DemoReportLinks(
                    application.state.pre_session_shares
                )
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
            elevenlabs_transport,
        )
        stop_reminders = asyncio.Event()
        reminder_worker = (
            asyncio.create_task(application.state.reminder_scheduler.watch(stop_reminders))
            if application_settings.mood_reminders_enabled
            else None
        )
        logger.info(
            "Moodi backend started and is ready to accept requests. | event=application_started "
            "app_env=%s recordings_dir=%s max_upload_mb=%s transcription_model=%s "
            "role_attribution_model=%s insights_model=%s insights_reasoning_effort=%s "
            "elevenlabs_configured=%s openai_configured=%s",
            application_settings.app_env,
            application_settings.recordings_path,
            application_settings.max_upload_mb,
            application_settings.elevenlabs_transcription_model,
            application_settings.openai_role_attribution_model,
            application_settings.openai_insights_model,
            application_settings.openai_insights_reasoning_effort,
            bool(application_settings.elevenlabs_api_key),
            bool(application_settings.openai_api_key),
        )
        try:
            yield
        finally:
            if reminder_worker is not None:
                stop_reminders.set()
                await reminder_worker
            logger.info("Moodi backend shut down. | event=application_stopped")

    application = FastAPI(
        title="Moodi API",
        lifespan=lifespan,
        openapi_url=None if application_settings.private_mode else "/openapi.json",
    )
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
    if not application_settings.private_mode:
        routes.include_router(recordings.router)
    for router in (
        transcriptions.router,
        session_insights.router,
        session_insights_review.router,
        next_session.router,
        actions.router,
        mood_reminders.router,
        reminders.router,
        activity_attempts.router,
        practice_attempts.router,
        journey_notes.router,
        pre_session_insights.router,
        wave.router,
    ):
        routes.include_router(router)
    if application_settings.private_mode:

        @application.middleware("http")
        async def require_private_account(request: Request, call_next):
            if request.url.path == "/health":
                return await call_next(request)
            accounts = request.app.state.accounts
            try:
                owner = await accounts.verify(request)
            except HTTPException as error:
                response = JSONResponse({"detail": error.detail}, status_code=error.status_code)
            else:
                request.state.owner = owner
                request.state.workspace_services = await run_in_threadpool(
                    accounts.for_owner, owner
                )
                response = await call_next(request)
            response.headers["Cache-Control"] = "no-store"
            return response

        routes.include_router(private_history.router)
        application.include_router(routes, prefix="/private-api")
    elif workspace_mode:

        @application.middleware("http")
        async def prevent_workspace_response_caching(request: Request, call_next):
            response = await call_next(request)
            if request.url.path.startswith("/api/"):
                response.headers["Cache-Control"] = "no-store"
            if request.url.path.startswith(("/therapist-review", "/pre-session-report")):
                for name, value in therapist_reviews.security_headers.items():
                    response.headers[name] = value
            return response

        if application_settings.agent_inspector_enabled:
            routes.include_router(agent.router)
        routes.include_router(demo_transcripts.router)
        routes.include_router(demo_cycle.router)
        if application_settings.therapist_review_enabled:
            routes.include_router(demo_cycle.report_router)
            routes.include_router(therapist_reviews.patient_router)
            routes.include_router(pre_session_shares.patient_router)
            application.include_router(therapist_reviews.reviewer_router)
            application.include_router(pre_session_shares.public_router)
        application.include_router(workspace_sessions.router, prefix="/api")
        application.include_router(
            routes, prefix="/api", dependencies=[Depends(workspace_sessions.use_workspace)]
        )
        if application_settings.workspace_web_dir:
            web_dir = application_settings.workspace_web_dir.resolve()
            reject_private_storage(web_dir)
            if any(web_dir.rglob(MARKER)):
                raise ValueError("Web assets must not include private storage")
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


def create_private_app() -> FastAPI:
    """Deployment entry point that cannot fall back to an unauthenticated target."""
    settings = get_settings()
    if not settings.private_mode:
        raise ValueError("Private service requires PRIVATE_MODE=true")
    return create_app(settings)


app = create_app()
