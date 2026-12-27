from contextlib import nullcontext
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, File, HTTPException, Request, UploadFile, status

from app.api.workspace_sessions import workspace_services
from app.core.logging import get_logger
from app.schemas.recordings import RecordingResponse
from app.services.demo_cycle import DemoCycleBlocked
from app.services.recording_storage import (
    EmptyRecordingError,
    InvalidRecordingTypeError,
    RecordingNotFoundError,
    RecordingStorage,
    RecordingStorageError,
    RecordingTooLargeError,
)

router = APIRouter(prefix="/recordings", tags=["recordings"])
logger = get_logger("api.recordings")


def get_recording_storage(request: Request) -> RecordingStorage:
    return workspace_services(request).recording_storage


@router.post("", response_model=RecordingResponse, status_code=status.HTTP_201_CREATED)
def create_recording(
    request: Request,
    file: Annotated[UploadFile, File(description="M4A, AAC, or WAV audio file")],
) -> RecordingResponse:
    storage = get_recording_storage(request)
    demo = workspace_services(request).demo_cycle

    try:
        with demo.own_recording() if demo else nullcontext():
            saved = storage.save(file)
    except DemoCycleBlocked as error:
        logger.warning(
            "Rejected recording upload because the workspace is on demo time. | "
            "event=recording_upload_rejected reason=demo_time"
        )
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    except EmptyRecordingError as error:
        logger.warning(
            "Rejected recording upload because the audio file is empty. | "
            "event=recording_upload_rejected reason=empty"
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(error)) from error
    except RecordingTooLargeError as error:
        logger.warning(
            "Rejected recording upload because it exceeds the upload size limit. | "
            "event=recording_upload_rejected reason=too_large"
        )
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(error),
        ) from error
    except InvalidRecordingTypeError as error:
        logger.warning(
            "Rejected recording upload because the audio format is unsupported. | "
            "event=recording_upload_rejected reason=unsupported_media_type"
        )
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(error),
        ) from error
    except RecordingStorageError as error:
        logger.error(
            "Could not save the uploaded recording to local storage. | "
            "event=recording_save_failed error_type=%s cause_type=%s",
            type(error).__name__,
            type(error.__cause__).__name__ if error.__cause__ else None,
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Could not save recording",
        ) from error
    finally:
        file.file.close()

    logger.info(
        "Recording upload saved durably to local storage. | event=recording_saved "
        "recording_id=%s extension=%s size_bytes=%s",
        saved.recording_id,
        saved.filename.rsplit(".", maxsplit=1)[-1],
        saved.size_bytes,
    )

    return RecordingResponse(
        id=saved.recording_id,
        filename=saved.filename,
        size_bytes=saved.size_bytes,
        status="saved",
    )


@router.delete("/{recording_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_recording(request: Request, recording_id: UUID) -> None:
    """Moodi no longer brings up a session the person deleted. Actions agreed in it are kept."""
    try:
        get_recording_storage(request).remove(recording_id)
    except RecordingNotFoundError as error:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Recording not found.") from error
    except OSError as error:
        logger.error(
            "Could not mark the recording as deleted. | "
            "event=recording_delete_failed error_type=%s",
            type(error).__name__,
        )
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR, "Could not delete recording"
        ) from error
