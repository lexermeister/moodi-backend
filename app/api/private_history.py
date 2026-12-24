from datetime import UTC, date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse

from app.api.recordings import create_recording
from app.api.workspace_sessions import workspace_services
from app.schemas.private_history import LibraryItem, Note, Schedule
from app.schemas.recordings import RecordingResponse
from app.services.recording_storage import RecordingNotFoundError

router = APIRouter(tags=["private history"])


@router.get("/session")
def session(request: Request) -> dict[str, UUID]:
    return {"user_id": request.state.owner}


@router.get("/schedule")
def get_schedule(request: Request) -> Schedule | None:
    services = workspace_services(request)
    appointment = services.session_reminder_service.load().appointment
    return (
        Schedule(date=appointment.date, time=appointment.time)
        if appointment
        else services.history.load(Schedule)
    )


@router.put("/schedule", status_code=204)
def put_schedule(request: Request, payload: Schedule) -> None:
    services = workspace_services(request)
    services.session_reminder_service.save_appointment(payload)
    services.history.save(payload)


@router.get("/note")
def get_note(request: Request) -> Note | None:
    return workspace_services(request).history.load(Note)


@router.put("/note", status_code=204)
def put_note(request: Request, payload: Note) -> None:
    workspace_services(request).history.save(payload)


@router.post("/recordings", status_code=201)
def save_recording(
    request: Request,
    file: UploadFile,
    duration_ms: Annotated[int, Form(ge=0)] = 0,
    session_date: Annotated[date | None, Form()] = None,
) -> RecordingResponse:
    saved = create_recording(request, file)
    now = datetime.now(UTC)
    item = LibraryItem(
        id=saved.id,
        duration_ms=duration_ms,
        created_at=now,
        session_date=session_date or now.date(),
    )
    try:
        workspace_services(request).history.add_recording(item)
    except OSError as error:
        raise HTTPException(503, "Could not save your session. Please try again.") from error
    return saved


@router.get("/library")
def library(request: Request) -> list[dict]:
    services = workspace_services(request)
    return services.history.library(services)


@router.delete("/library/{recording_id}", status_code=204)
def archive(request: Request, recording_id: UUID) -> None:
    try:
        workspace_services(request).history.archive(recording_id)
    except FileNotFoundError as error:
        raise HTTPException(404, "Session not found.") from error


@router.get("/recordings/{recording_id}/audio")
def audio(request: Request, recording_id: UUID) -> FileResponse:
    try:
        path = workspace_services(request).recording_storage.find(recording_id)
    except RecordingNotFoundError as error:
        raise HTTPException(404, "Recording not found.") from error
    return FileResponse(path, filename=path.name, headers={"X-Content-Type-Options": "nosniff"})
