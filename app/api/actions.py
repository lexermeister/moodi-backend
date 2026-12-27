from datetime import date
from typing import Annotated, Never
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request, Response, status

from app.api.agent import agent_operation
from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.actions import (
    Action,
    ActionReviewConfirmationRequest,
    ActionReviewConfirmationResponse,
    AmendMoodEntryRequest,
    ConfirmMoodEntryRequest,
    MoodActionListResponse,
    MoodCandidateResolutionResponse,
    MoodCandidateReviewRequest,
    MoodCandidateReviewResponse,
    MoodEntry,
    MoodEntryExportRequest,
    MoodEntryExportResponse,
    MoodEntryListResponse,
    SaveMoodEntryDraftRequest,
    SaveTodoOutcomeRequest,
    TodoAction,
    TodoDueDateRequest,
)
from app.schemas.mood_preparation import (
    OpenDailyMoodRequest,
    PrepareMoodReflectionRequest,
    PrepareMoodRequest,
    PrepareMoodSummaryRequest,
)
from app.services.actions import (
    ActionConflictError,
    ActionNotFoundError,
    ActionService,
    ActionStorageError,
    ActionValidationError,
)
from app.services.recording_storage import RecordingNotFoundError

router = APIRouter(tags=["actions"])
logger = get_logger("api.actions")

_ACTION_OPERATIONS = {
    "action_candidate_review_failed": "save the proposed action review",
    "action_review_confirmation_failed": "confirm the action reviews",
    "action_review_confirmation_load_failed": "load the action review confirmation",
    "action_candidate_review_load_failed": "load the proposed action review",
    "action_candidate_resolution_failed": "resolve the proposed action against existing actions",
    "actions_list_failed": "list actions",
    "action_schedule_read_failed": "load the action schedule",
    "action_schedule_update_failed": "save the action schedule",
    "action_load_failed": "load the action",
    "action_delete_failed": "delete the action and its associated data",
    "todo_outcome_failed": "save the to-do outcome",
    "todo_completion_failed": "complete the to-do",
    "session_reminder_failed": "access the session reminder",
    "push_device_failed": "update the push device",
    "reminder_feed_failed": "load reminders",
    "reminder_open_failed": "open the reminder",
    "reminder_preferences_read_failed": "load reminder preferences",
    "reminder_preferences_update_failed": "update reminder preferences",
    "action_reminder_targets_failed": "load reminder settings for actions",
    "recurring_reminder_read_failed": "load the recurring reminder",
    "recurring_reminder_update_failed": "update the recurring reminder",
    "todo_reminder_targets_failed": "load To-dos for reminder settings",
    "todo_reminder_read_failed": "load the To-do reminder",
    "todo_reminder_update_failed": "update the To-do reminder",
    "todo_due_date_update_failed": "update the to-do due date",
    "mood_entry_draft_failed": "save the mood entry draft",
    "mood_entry_confirm_failed": "confirm the mood entry",
    "mood_entry_amend_failed": "amend the mood entry",
    "mood_entry_delete_failed": "delete the mood entry",
    "mood_entries_list_failed": "list mood entries",
    "mood_entries_export_failed": "export mood entries",
    "mood_daily_open_failed": "open the daily check-in",
    "mood_preparation_failed": "prepare the check-in",
    "mood_reflection_failed": "prepare the reflection",
    "mood_summary_failed": "summarize the mood check-in",
}


def get_action_service(request: Request) -> ActionService:
    return workspace_services(request).action_service


def _require_action_recording(request: Request, recording_id: UUID) -> None:
    workspace_services(request).recording_storage.find(
        recording_id, include_demo=request.app.state.settings.demo_sources_enabled
    )


def _raise_action_error(error: Exception, *, event: str) -> Never:
    if isinstance(error, ActionNotFoundError):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    if isinstance(error, ActionConflictError):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    if isinstance(error, ActionValidationError):
        logger.warning(
            "Could not %s because action data failed validation. | event=%s reason=%s",
            _ACTION_OPERATIONS[event],
            event,
            error.reason,
        )
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(error),
        ) from error
    if isinstance(error, ActionStorageError):
        logger.error(
            "Could not %s because local storage failed. | event=%s error_type=%s cause_type=%s",
            _ACTION_OPERATIONS[event],
            event,
            type(error).__name__,
            type(error.__cause__).__name__ if error.__cause__ else None,
        )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not access Action data",
        ) from error
    raise error


@router.put(
    "/recordings/{recording_id}/action-candidates/{candidate_id}/review",
    response_model=MoodCandidateReviewResponse,
)
def review_record_mood_candidate(
    recording_id: UUID,
    candidate_id: str,
    payload: MoodCandidateReviewRequest,
    request: Request,
) -> MoodCandidateReviewResponse:
    try:
        _require_action_recording(request, recording_id)
        review = get_action_service(request).review_candidate(
            recording_id,
            candidate_id,
            payload,
        )
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="action_candidate_review_failed")

    logger.info(
        "Saved the review decision for a proposed action. | event=action_candidate_reviewed "
        "recording_id=%s disposition=%s",
        recording_id,
        review.disposition,
    )
    return review


@router.put(
    "/recordings/{recording_id}/actions/confirmation",
    response_model=ActionReviewConfirmationResponse,
)
def confirm_recording_actions(
    recording_id: UUID,
    payload: ActionReviewConfirmationRequest,
    request: Request,
    include_todos: bool = False,
) -> ActionReviewConfirmationResponse:
    try:
        _require_action_recording(request, recording_id)
        confirmation = get_action_service(request).confirm_action_reviews(
            recording_id, payload, include_todos=include_todos
        )
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="action_review_confirmation_failed")
    logger.info(
        "Confirmed the action reviews for the recording. | event=action_reviews_confirmed "
        "recording_id=%s action_count=%s",
        recording_id,
        len(confirmation.action_ids),
    )
    return confirmation


@router.get(
    "/recordings/{recording_id}/actions/confirmation",
    response_model=ActionReviewConfirmationResponse,
)
def get_recording_actions_confirmation(
    recording_id: UUID, request: Request, include_todos: bool = False
) -> ActionReviewConfirmationResponse:
    try:
        _require_action_recording(request, recording_id)
        return get_action_service(request).load_action_review_confirmation(
            recording_id, include_todos=include_todos
        )
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="action_review_confirmation_load_failed")


@router.get(
    "/recordings/{recording_id}/action-candidates/{candidate_id}/review",
    response_model=MoodCandidateReviewResponse,
)
def get_record_mood_candidate_review(
    recording_id: UUID,
    candidate_id: str,
    request: Request,
) -> MoodCandidateReviewResponse:
    try:
        _require_action_recording(request, recording_id)
        return get_action_service(request).load_candidate_review(recording_id, candidate_id)
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="action_candidate_review_load_failed")


@router.get(
    "/recordings/{recording_id}/action-candidates/{candidate_id}/resolution",
    response_model=MoodCandidateResolutionResponse,
    summary="Resolve a Record mood candidate against current Actions",
    description=(
        "Reports whether the candidate needs setup, has already been reviewed, or can use an "
        "existing active ongoing Record mood Action. An incompatible ongoing Action is returned "
        "as a conflict resolution and is never changed by this operation."
    ),
)
def resolve_record_mood_candidate(
    recording_id: UUID,
    candidate_id: str,
    request: Request,
) -> MoodCandidateResolutionResponse:
    try:
        _require_action_recording(request, recording_id)
        return get_action_service(request).resolve_candidate(recording_id, candidate_id)
    except RecordingNotFoundError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="action_candidate_resolution_failed")


@router.get("/actions", response_model=MoodActionListResponse)
def list_mood_actions(
    request: Request,
    recording_id: Annotated[UUID | None, Query()] = None,
    include_todos: bool = False,
) -> MoodActionListResponse:
    try:
        actions = get_action_service(request).list_actions(recording_id)
    except ActionStorageError as error:
        _raise_action_error(error, event="actions_list_failed")
    return MoodActionListResponse(
        actions=actions
        if include_todos
        else [action for action in actions if action.type != "todo"]
    )


@router.get("/actions/confirmed", response_model=MoodActionListResponse)
def list_confirmed_actions(request: Request) -> MoodActionListResponse:
    service = get_action_service(request)
    try:
        return MoodActionListResponse(
            actions=[
                action
                for action in service.list_actions()
                if action.state == "active" and service.action_is_confirmed(action)
            ]
        )
    except ActionStorageError as error:
        _raise_action_error(error, event="actions_list_failed")


@router.get("/actions/{action_id}", response_model=Action)
def get_mood_action(action_id: UUID, request: Request) -> Action:
    try:
        return get_action_service(request).load_action(action_id)
    except (ActionNotFoundError, ActionStorageError) as error:
        _raise_action_error(error, event="action_load_failed")


@router.put("/actions/{action_id}/outcome", response_model=TodoAction)
def save_todo_outcome(
    action_id: UUID, payload: SaveTodoOutcomeRequest, request: Request
) -> TodoAction:
    services = workspace_services(request)
    try:
        action, _ = services.action_service.save_todo_outcome(
            action_id, payload, services.todo_reminder_service.now()
        )
        return action
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="todo_outcome_failed")


@router.put("/actions/{action_id}/completion", response_model=TodoAction)
def complete_todo(action_id: UUID, request: Request) -> TodoAction:
    try:
        action = get_action_service(request).complete_todo(action_id)
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="todo_completion_failed")
    logger.info("Saved to-do completion. | event=todo_completed action_id=%s", action_id)
    return action


@router.put("/actions/{action_id}/completion/{occurrence_date}", response_model=TodoAction)
def complete_todo_occurrence(
    action_id: UUID, occurrence_date: date, request: Request
) -> TodoAction:
    services = workspace_services(request)
    try:
        return services.action_service.complete_todo_occurrence(
            action_id, occurrence_date, services.todo_reminder_service.now()
        )
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="todo_completion_failed")


@router.put("/actions/{action_id}/due-date", response_model=TodoAction)
def update_todo_due_date(
    action_id: UUID, payload: TodoDueDateRequest, request: Request
) -> TodoAction:
    try:
        action = get_action_service(request).update_todo_due_date(action_id, payload)
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="todo_due_date_update_failed")
    logger.info("Saved the to-do due date. | event=todo_due_date_updated action_id=%s", action_id)
    return action


@router.delete(
    "/actions/{action_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Permanently delete a mood Action",
    description=(
        "Deletes the Action, all of its mood entries and drafts, their revision history, "
        "and the candidate review that activated it. The source recording, transcript, and "
        "session insights are preserved, so the candidate can be reviewed and activated again."
    ),
    responses={
        status.HTTP_404_NOT_FOUND: {"description": "The Action does not exist."},
        status.HTTP_409_CONFLICT: {
            "description": "The stored candidate review no longer matches the Action."
        },
        status.HTTP_502_BAD_GATEWAY: {
            "description": "The Action data could not be deleted safely."
        },
    },
)
def delete_mood_action(action_id: UUID, request: Request) -> Response:
    try:
        action, entry_count = get_action_service(request).delete_action(action_id)
    except (ActionNotFoundError, ActionConflictError, ActionStorageError) as error:
        _raise_action_error(error, event="action_delete_failed")
    logger.info(
        "Deleted the action and its associated entries and drafts. | event=action_deleted "
        "action_id=%s recording_id=%s entry_count=%s",
        action_id,
        action.recording_id,
        entry_count,
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/actions/{action_id}/entries/today", response_model=MoodEntry)
def open_daily_mood(action_id: UUID, payload: OpenDailyMoodRequest, request: Request) -> MoodEntry:
    try:
        return get_action_service(request).open_daily(
            action_id, payload.time_zone, adaptive=payload.adaptive
        )
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_daily_open_failed")


@router.post("/actions/{action_id}/entries/{entry_id}/prepare", response_model=MoodEntry)
def prepare_mood_entry(
    action_id: UUID, entry_id: UUID, request: Request, payload: PrepareMoodRequest | None = None
) -> MoodEntry:
    try:
        with agent_operation(request, action_id=action_id, entry_id=entry_id) as trace:
            return workspace_services(request).mood_preparation_service.prepare(
                action_id,
                entry_id,
                retry=payload.retry if payload is not None else False,
                trace=trace,
            )
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_preparation_failed")


@router.post("/actions/{action_id}/entries/{entry_id}/reflect", response_model=MoodEntry)
def prepare_mood_reflection(
    action_id: UUID, entry_id: UUID, payload: PrepareMoodReflectionRequest, request: Request
) -> MoodEntry:
    try:
        with agent_operation(request, action_id=action_id, entry_id=entry_id) as trace:
            return workspace_services(request).mood_preparation_service.reflect(
                action_id, entry_id, payload.expected_revision, retry=payload.retry, trace=trace
            )
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_reflection_failed")


@router.post("/actions/{action_id}/entries/{entry_id}/summary", response_model=MoodEntry)
def summarize_mood_entry(
    action_id: UUID, entry_id: UUID, payload: PrepareMoodSummaryRequest, request: Request
) -> MoodEntry:
    try:
        with agent_operation(request, action_id=action_id, entry_id=entry_id) as trace:
            return workspace_services(request).mood_preparation_service.summarize(
                action_id,
                entry_id,
                payload.expected_revision,
                retry=payload.retry,
                check_support_only=payload.check_support_only,
                trace=trace,
            )
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_summary_failed")


@router.put("/actions/{action_id}/entries/{entry_id}/draft", response_model=MoodEntry)
def save_mood_entry_draft(
    action_id: UUID,
    entry_id: UUID,
    payload: SaveMoodEntryDraftRequest,
    request: Request,
) -> MoodEntry:
    try:
        return get_action_service(request).save_draft(action_id, entry_id, payload)
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_entry_draft_failed")


@router.post("/actions/{action_id}/entries/{entry_id}/confirm", response_model=MoodEntry)
def confirm_mood_entry(
    action_id: UUID,
    entry_id: UUID,
    payload: ConfirmMoodEntryRequest,
    request: Request,
) -> MoodEntry:
    try:
        entry = get_action_service(request).confirm_entry(action_id, entry_id, payload)
        with agent_operation(request, action_id=action_id, entry_id=entry_id) as trace:
            if trace:
                trace.confirmed(entry)
        return entry
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_entry_confirm_failed")


@router.patch("/actions/{action_id}/entries/{entry_id}", response_model=MoodEntry)
def amend_mood_entry(
    action_id: UUID,
    entry_id: UUID,
    payload: AmendMoodEntryRequest,
    request: Request,
) -> MoodEntry:
    try:
        return get_action_service(request).amend_entry(action_id, entry_id, payload)
    except (
        ActionNotFoundError,
        ActionConflictError,
        ActionValidationError,
        ActionStorageError,
    ) as error:
        _raise_action_error(error, event="mood_entry_amend_failed")


@router.delete(
    "/actions/{action_id}/entries/{entry_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_mood_entry(action_id: UUID, entry_id: UUID, request: Request) -> Response:
    try:
        get_action_service(request).delete_entry(action_id, entry_id)
    except (ActionNotFoundError, ActionStorageError) as error:
        _raise_action_error(error, event="mood_entry_delete_failed")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/actions/{action_id}/entries", response_model=MoodEntryListResponse)
def list_mood_entries(
    action_id: UUID,
    request: Request,
    date_from: Annotated[date | None, Query(alias="from")] = None,
    date_to: Annotated[date | None, Query(alias="to")] = None,
) -> MoodEntryListResponse:
    if date_from and date_to and date_to < date_from:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Entry date range is invalid",
        )
    try:
        entries = get_action_service(request).list_entries(action_id, date_from, date_to)
    except (ActionNotFoundError, ActionStorageError) as error:
        _raise_action_error(error, event="mood_entries_list_failed")
    return MoodEntryListResponse(entries=[entry for entry in entries if not entry.prepared_only])


@router.post("/actions/{action_id}/entries/export", response_model=MoodEntryExportResponse)
def export_mood_entries(
    action_id: UUID,
    payload: MoodEntryExportRequest,
    request: Request,
) -> MoodEntryExportResponse:
    try:
        service = get_action_service(request)
        action = service.load_action(action_id)
        entries = service.export_entries(action_id, payload.entry_ids)
    except (ActionNotFoundError, ActionValidationError, ActionStorageError) as error:
        _raise_action_error(error, event="mood_entries_export_failed")
    return MoodEntryExportResponse(
        action=action,
        entries=entries,
        exported_at=service.now(),
    )
