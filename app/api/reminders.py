from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import SecretStr

from app.api.actions import _raise_action_error
from app.api.workspace_sessions import workspace_services
from app.schemas.action_schedule import ActionScheduleUpdate
from app.schemas.actions import (
    Action,
    ActivityAction,
    MoodAction,
    MoodEntry,
    PracticeAction,
    TodoAction,
)
from app.schemas.mood_reminders import MoodReminderCard
from app.schemas.reminders import (
    RecurringActionKind,
    RecurringReminderCard,
    RecurringReminderRule,
    RecurringReminderSettings,
    RecurringReminderUpdate,
    ReminderCategory,
    ReminderPreferences,
    ReminderPreferenceUpdate,
    SessionAppointment,
    SessionAppointmentUpdate,
    SessionReminderCard,
    SessionReminderSettings,
    SessionReminderUpdate,
    TodoReminderCard,
    TodoReminderSettings,
    TodoReminderUpdate,
)
from app.schemas.session_insights import StrictModel
from app.services.actions import ActionError, ActionNotFoundError
from app.services.mood_reminders import MoodReminderExpiredError

router = APIRouter(tags=["reminders"])


class ActionScheduleSettings(StrictModel):
    action: Action
    confirmed: bool
    available: bool
    editable: bool
    category_enabled: bool
    revision: int
    legacy_alert: RecurringReminderRule | None = None


class CheckInReminder(StrictModel):
    kind: Literal["check_in"] = "check_in"
    card: MoodReminderCard


class ActionReminder(StrictModel):
    kind: Literal["todo"] = "todo"
    card: TodoReminderCard


class RecurringActionReminder(StrictModel):
    kind: RecurringActionKind
    card: RecurringReminderCard


class ReminderFeed(StrictModel):
    check_ins_available: bool
    session: SessionReminderCard | None = None
    reminders: list[CheckInReminder | ActionReminder | RecurringActionReminder]


class CheckInDestination(StrictModel):
    kind: Literal["check_in"] = "check_in"
    entry: MoodEntry


class TodoDestination(StrictModel):
    kind: Literal["todo"] = "todo"
    action: TodoAction


@router.get("/reminders", response_model=ReminderFeed)
def feed(request: Request, response: Response) -> ReminderFeed:
    services = workspace_services(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        check_ins = services.mood_reminder_service.feed()
        return ReminderFeed(
            check_ins_available=check_ins.enabled,
            session=services.session_reminder_service.card(),
            reminders=[CheckInReminder(card=card) for card in check_ins.reminders]
            + [ActionReminder(card=card) for card in services.todo_reminder_service.feed()]
            + [
                RecurringActionReminder(kind=kind, card=card)
                for kind, card in services.recurring_reminder_service.feed()
            ],
        )
    except ActionError as error:
        _raise_action_error(error, event="reminder_feed_failed")


@router.post("/reminders/{kind}/{action_id}/{reminder_id}/open")
def open_reminder(
    kind: Literal["todo", "check_in"] | RecurringActionKind,
    action_id: UUID,
    reminder_id: UUID,
    request: Request,
    response: Response,
) -> CheckInDestination | TodoDestination | RecurringActionReminder:
    services = workspace_services(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        if kind == "check_in":
            return CheckInDestination(
                entry=services.mood_reminder_service.open(action_id, reminder_id)
            )
        if kind == "todo":
            service = services.todo_reminder_service
            action = service.actions.load_todo(action_id)
            card = service.card(action, service.now())
            if card and card.id == reminder_id:
                return TodoDestination(action=action)
        else:
            recurring = services.recurring_reminder_service
            target = recurring.actions.load_recurring_action(action_id)
            target_kind = "activity" if isinstance(target, ActivityAction) else "practice"
            active = recurring.card(target, recurring.now()) if kind == target_kind else None
            if active and active.id == reminder_id:
                return RecurringActionReminder(kind=kind, card=active)
    except (MoodReminderExpiredError, ActionNotFoundError):
        pass
    except ActionError as error:
        _raise_action_error(error, event="reminder_open_failed")
    raise HTTPException(status_code=410, detail="This reminder is no longer available.")


@router.get("/reminders/preferences")
def get_preferences(request: Request, response: Response) -> ReminderPreferences:
    response.headers["Cache-Control"] = "no-store"
    try:
        return workspace_services(request).action_service.reminder_preferences()
    except ActionError as error:
        _raise_action_error(error, event="reminder_preferences_read_failed")


@router.put("/reminders/preferences/{category}")
def set_preference(
    category: ReminderCategory, payload: ReminderPreferenceUpdate, request: Request
) -> ReminderPreferences:
    try:
        return workspace_services(request).action_service.set_reminder_category(
            category, payload.enabled
        )
    except ActionError as error:
        _raise_action_error(error, event="reminder_preferences_update_failed")


@router.get("/reminders/todos")
def list_todo_reminder_targets(request: Request, response: Response) -> list[TodoAction]:
    service = workspace_services(request).todo_reminder_service
    response.headers["Cache-Control"] = "no-store"
    try:
        return service.configurable_todos()
    except ActionError as error:
        _raise_action_error(error, event="todo_reminder_targets_failed")


def _schedule_context(request: Request, action: Action):
    services = workspace_services(request)
    if isinstance(action, MoodAction):
        service = services.mood_reminder_service
        return (
            service.enabled and action.settings.configuration.input_kind == "numeric_0_10",
            "check_ins",
            service.now(),
        )
    service = (
        services.todo_reminder_service
        if isinstance(action, TodoAction)
        else services.recurring_reminder_service
    )
    return service.enabled, "actions", service.now()


def _schedule_settings(request: Request, action: Action) -> ActionScheduleSettings:
    actions = workspace_services(request).action_service
    available, category, _ = _schedule_context(request, action)
    legacy = (
        actions.load_recurring_reminder(action.id)
        if isinstance(action, (ActivityAction, PracticeAction))
        else None
    )
    return ActionScheduleSettings(
        action=action,
        legacy_alert=legacy.rule if legacy else None,
        confirmed=actions.action_is_confirmed(action),
        available=available,
        editable=action.state == "active"
        and not (isinstance(action, TodoAction) and action.completed_at),
        category_enabled=getattr(actions.reminder_preferences(), category),
        revision=action.revision,
    )


@router.get("/actions/{action_id}/action-schedule")
def get_action_schedule(
    action_id: UUID, request: Request, response: Response
) -> ActionScheduleSettings:
    response.headers["Cache-Control"] = "no-store"
    try:
        return _schedule_settings(
            request, workspace_services(request).action_service.load_action(action_id)
        )
    except ActionError as error:
        _raise_action_error(error, event="action_schedule_read_failed")


@router.put("/actions/{action_id}/action-schedule")
def update_action_schedule(
    action_id: UUID,
    payload: ActionScheduleUpdate,
    request: Request,
    response: Response,
) -> ActionScheduleSettings:
    response.headers["Cache-Control"] = "no-store"
    actions = workspace_services(request).action_service
    try:
        available, _, now = _schedule_context(request, actions.load_action(action_id))
        return _schedule_settings(
            request,
            actions.update_action_schedule(
                action_id,
                payload,
                available=available,
                now=now,
            ),
        )
    except ActionError as error:
        _raise_action_error(error, event="action_schedule_update_failed")


@router.get("/actions/{action_id}/todo-reminder")
def get_todo_reminder(
    action_id: UUID, request: Request, response: Response
) -> TodoReminderSettings:
    service = workspace_services(request).todo_reminder_service
    response.headers["Cache-Control"] = "no-store"
    try:
        return service.settings(service.actions.load_todo(action_id))
    except ActionError as error:
        _raise_action_error(error, event="todo_reminder_read_failed")


@router.put("/actions/{action_id}/todo-reminder")
def update_todo_reminder(
    action_id: UUID, payload: TodoReminderUpdate, request: Request
) -> TodoReminderSettings:
    try:
        return workspace_services(request).todo_reminder_service.update(action_id, payload)
    except ActionError as error:
        _raise_action_error(error, event="todo_reminder_update_failed")


@router.get("/reminders/action-targets")
def list_action_reminder_targets(
    request: Request, response: Response
) -> list[TodoAction | ActivityAction | PracticeAction]:
    services = workspace_services(request)
    response.headers["Cache-Control"] = "no-store"
    try:
        return (
            services.todo_reminder_service.configurable_todos()
            + services.recurring_reminder_service.configurable_actions()
        )
    except ActionError as error:
        _raise_action_error(error, event="action_reminder_targets_failed")


@router.get("/actions/{action_id}/recurring-reminder")
def get_recurring_reminder(
    action_id: UUID, request: Request, response: Response
) -> RecurringReminderSettings:
    service = workspace_services(request).recurring_reminder_service
    response.headers["Cache-Control"] = "no-store"
    try:
        return service.settings(action_id, service.actions.load_recurring_reminder(action_id))
    except ActionError as error:
        _raise_action_error(error, event="recurring_reminder_read_failed")


@router.put("/actions/{action_id}/recurring-reminder")
def update_recurring_reminder(
    action_id: UUID, payload: RecurringReminderUpdate, request: Request
) -> RecurringReminderSettings:
    try:
        return workspace_services(request).recurring_reminder_service.update(action_id, payload)
    except ActionError as error:
        _raise_action_error(error, event="recurring_reminder_update_failed")


@router.get("/reminders/session/settings")
def get_session_reminder_settings(request: Request, response: Response) -> SessionReminderSettings:
    response.headers["Cache-Control"] = "no-store"
    try:
        return workspace_services(request).session_reminder_service.load()
    except ActionError as error:
        _raise_action_error(error, event="session_reminder_failed")


@router.put("/reminders/session/settings")
def update_session_reminder_settings(
    payload: SessionReminderUpdate, request: Request
) -> SessionReminderSettings:
    try:
        return workspace_services(request).session_reminder_service.update(
            payload.enabled, payload.lead_hours
        )
    except ActionError as error:
        _raise_action_error(error, event="session_reminder_failed")


@router.put("/reminders/session/appointment")
def save_session_appointment(
    payload: SessionAppointmentUpdate, request: Request
) -> SessionReminderSettings:
    service = workspace_services(request).session_reminder_service
    appointment = SessionAppointment(**payload.model_dump(exclude={"expected"}))
    guard = {"expected": payload.expected} if "expected" in payload.model_fields_set else {}
    try:
        return service.save_appointment(appointment, **guard)
    except ActionError as error:
        _raise_action_error(error, event="session_reminder_failed")


@router.post("/reminders/session/{reminder_id}/open")
def open_session_reminder(reminder_id: UUID, request: Request) -> SessionReminderCard:
    try:
        card = workspace_services(request).session_reminder_service.card()
        if card and card.id == reminder_id:
            return card
    except ActionError as error:
        _raise_action_error(error, event="session_reminder_failed")
    raise HTTPException(status_code=410, detail="This session reminder is no longer available.")


class PushDeviceSettings(StrictModel):
    available: bool
    registered: bool
    details: bool


class RegisterPushDevice(StrictModel):
    token: SecretStr


@router.get("/reminders/push/devices/{installation}")
def get_push_device(installation: UUID, request: Request, response: Response) -> PushDeviceSettings:
    service = workspace_services(request).push_reminders
    response.headers["Cache-Control"] = "no-store"
    try:
        return PushDeviceSettings(
            available=service.enabled,
            registered=service.registered(installation),
            details=service.shows_details(installation),
        )
    except ActionError as error:
        _raise_action_error(error, event="push_device_failed")


@router.put("/reminders/push/devices/{installation}", status_code=204)
def register_push_device(installation: UUID, payload: RegisterPushDevice, request: Request) -> None:
    service = workspace_services(request).push_reminders
    if not service.enabled:
        raise HTTPException(409, "iPhone push reminders are unavailable.")
    try:
        service.register(installation, payload.token.get_secret_value())
    except ActionError as error:
        _raise_action_error(error, event="push_device_failed")


@router.put("/reminders/push/devices/{installation}/details")
def set_push_details(
    installation: UUID, payload: ReminderPreferenceUpdate, request: Request, response: Response
) -> PushDeviceSettings:
    try:
        workspace_services(request).push_reminders.set_details(installation, payload.enabled)
    except ActionError as error:
        _raise_action_error(error, event="push_device_failed")
    return get_push_device(installation, request, response)


@router.put("/reminders/push/devices/{installation}/refresh", status_code=204)
def refresh_push_device(installation: UUID, payload: RegisterPushDevice, request: Request) -> None:
    service = workspace_services(request).push_reminders
    if not service.enabled:
        raise HTTPException(409, "iPhone push reminders are unavailable.")
    try:
        service.register(installation, payload.token.get_secret_value(), renew_only=True)
    except ActionError as error:
        _raise_action_error(error, event="push_device_failed")


@router.delete("/reminders/push/devices/{installation}", status_code=204)
def unregister_push_device(installation: UUID, request: Request) -> None:
    try:
        workspace_services(request).push_reminders.unregister(installation)
    except ActionError as error:
        _raise_action_error(error, event="push_device_failed")
