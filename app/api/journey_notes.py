"""Read, edit and delete the person's own notes. Wave creates them after a confirmed draft."""

from typing import Never
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, status

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.journey_notes import JourneyNote, JourneyNoteList, UpdateJourneyNoteRequest
from app.services.journey_notes import (
    JourneyNoteConflict,
    JourneyNoteNotFound,
    JourneyNoteService,
    JourneyNoteStorageError,
)

router = APIRouter(prefix="/journey-notes", tags=["journey notes"])
logger = get_logger("api.journey_notes")


def _service(request: Request) -> JourneyNoteService:
    return workspace_services(request).journey_note_service


def _raise(error: Exception) -> Never:
    if isinstance(error, JourneyNoteNotFound):
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(error)) from error
    if isinstance(error, JourneyNoteConflict):
        raise HTTPException(status.HTTP_409_CONFLICT, str(error)) from error
    if isinstance(error, JourneyNoteStorageError):
        logger.error(
            "Could not use the saved notes because local storage failed. | "
            "event=journey_notes_failed error_type=%s",
            type(error).__name__,
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Could not access your notes") from error
    raise error


@router.get("")
def list_notes(request: Request) -> JourneyNoteList:
    try:
        return JourneyNoteList(notes=_service(request).list())
    except Exception as error:
        _raise(error)


@router.put("/{note_id}")
def update_note(note_id: UUID, payload: UpdateJourneyNoteRequest, request: Request) -> JourneyNote:
    try:
        return _service(request).update(note_id, payload)
    except Exception as error:
        _raise(error)


@router.delete("/{note_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_note(note_id: UUID, request: Request) -> None:
    try:
        _service(request).delete(note_id)
    except Exception as error:
        _raise(error)
