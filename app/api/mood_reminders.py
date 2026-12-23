from secrets import compare_digest
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.actions import MoodAction, MoodEntry
from app.schemas.mood_reminders import (
    MoodReminderFeed,
    MoodReminderPreference,
    MoodReminderRun,
    MoodSchedulePreview,
    MoodScheduleUpdate,
)
from app.services.actions import (
    ActionConflictError,
    ActionNotFoundError,
    ActionStorageError,
    ActionValidationError,
)
from app.services.mood_reminders import MoodReminderExpiredError, MoodReminderService

router = APIRouter(tags=["mood reminders"])
logger = get_logger("api.mood_reminders")


def service(request: Request) -> MoodReminderService:
    return workspace_services(request).mood_reminder_service


def storage_error(error: ActionStorageError) -> HTTPException:
    logger.warning("event=mood_reminder_storage_failed error_type=%s", type(error).__name__)
    return HTTPException(status_code=500, detail="Could not load or update the reminder.")


@router.get("/reminders/mood", response_model=MoodReminderFeed)
def list_reminders(request: Request, response: Response) -> MoodReminderFeed:
    response.headers["Cache-Control"] = "no-store"
    try:
        return service(request).feed()
    except ActionStorageError as error:
        raise storage_error(error) from error


@router.put("/actions/{action_id}/reminders", response_model=MoodAction)
def update_preference(
    action_id: UUID, payload: MoodReminderPreference, request: Request
) -> MoodAction:
    reminders = service(request)
    try:
        return reminders.actions.set_mood_reminders(
            action_id,
            payload.enabled,
            payload.expected_revision,
            available=reminders.enabled,
            now=reminders.now(),
        )
    except ActionNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ActionConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ActionStorageError as error:
        raise storage_error(error) from error


@router.get("/actions/{action_id}/schedule", response_model=MoodSchedulePreview)
def get_schedule(action_id: UUID, request: Request, response: Response) -> MoodSchedulePreview:
    response.headers["Cache-Control"] = "no-store"
    reminders = service(request)
    try:
        return reminders.schedule_preview(reminders.actions.load_mood_action(action_id))
    except ActionNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ActionStorageError as error:
        raise storage_error(error) from error


@router.put("/actions/{action_id}/schedule", response_model=MoodSchedulePreview)
def update_schedule(
    action_id: UUID, payload: MoodScheduleUpdate, request: Request
) -> MoodSchedulePreview:
    reminders = service(request)
    try:
        action = reminders.actions.update_mood_schedule(
            action_id,
            payload,
            available=reminders.enabled,
            now=reminders.now(),
        )
        return reminders.schedule_preview(action)
    except ActionNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ActionConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ActionValidationError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except ActionStorageError as error:
        raise storage_error(error) from error


@router.post("/reminders/mood/{action_id}/{reminder_id}/open", response_model=MoodEntry)
def open_reminder(action_id: UUID, reminder_id: UUID, request: Request) -> MoodEntry:
    try:
        return service(request).open(action_id, reminder_id)
    except MoodReminderExpiredError as error:
        raise HTTPException(status_code=410, detail=str(error)) from error
    except ActionStorageError as error:
        raise storage_error(error) from error


@router.post(
    "/internal/reminders/mood/{action_id}/run",
    response_model=MoodReminderRun,
    include_in_schema=False,
)
def run_reminder_now(action_id: UUID, request: Request) -> MoodReminderRun:
    if request.app.state.settings.workspace_origin or request.app.state.settings.private_mode:
        raise HTTPException(status_code=404)
    token = request.app.state.settings.mood_reminder_test_token
    authorization = request.headers.get("authorization", "")
    if (
        token is None
        or not token.get_secret_value()
        or not compare_digest(authorization.encode(), f"Bearer {token.get_secret_value()}".encode())
    ):
        raise HTTPException(status_code=404)
    try:
        return service(request).run(action_id, force=True)
    except ActionNotFoundError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except ActionConflictError:
        return MoodReminderRun(status="ineligible")
    except ActionStorageError as error:
        raise storage_error(error) from error
