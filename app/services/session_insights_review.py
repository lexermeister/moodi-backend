import json
import os
import re
from contextlib import AbstractContextManager, suppress
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

from app.schemas.session_insights import InsightSectionKey
from app.schemas.session_insights_review import (
    InsightReviewItemRequest,
    ReviewedInsightItem,
    ReviewedInsightSection,
    SessionInsightsReviewRequest,
    SessionInsightsReviewResponse,
)
from app.services.session_insights import CompletedSessionInsights, SessionInsightsService

SUFFIX = ".insights-review.json"


class InsightsReviewError(Exception):
    """Base error raised while loading or saving a reviewed insights layer."""


class InsightsReviewDraftNotFoundError(InsightsReviewError):
    """Raised when no generated insights draft exists for review."""


class InsightsReviewNotFoundError(InsightsReviewError):
    """Raised when no reviewed layer has been saved."""


class InsightsReviewConflictError(InsightsReviewError):
    """Raised when a review belongs to a different generated draft."""


class InsightsReviewValidationError(InsightsReviewError):
    """Raised when a review does not match its generated draft."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


class InsightsReviewStorageError(InsightsReviewError):
    """Raised when a reviewed layer cannot be loaded or saved."""


class SessionInsightsReviewService:
    def __init__(
        self,
        directory: Path,
        insights_service: SessionInsightsService,
        content_lock: AbstractContextManager | None = None,
    ) -> None:
        self.directory = directory
        self.insights_service = insights_service
        self._write_lock = content_lock or Lock()

    def load(self, recording_id: UUID) -> SessionInsightsReviewResponse:
        current = self.load_saved(recording_id)
        if current.status != "reviewed":
            raise InsightsReviewNotFoundError("No reviewed session insights were found")
        return current

    def recording_ids(self) -> list[UUID]:
        """Every session with a saved review, whether or not it is still current."""
        return [UUID(path.name.split(".")[0]) for path in self.directory.glob(f"*{SUFFIX}")]

    def load_saved(self, recording_id: UUID) -> SessionInsightsReviewResponse:
        return self._load_saved(recording_id, self._load_draft(recording_id))

    def _load_saved(
        self, recording_id: UUID, draft: CompletedSessionInsights
    ) -> SessionInsightsReviewResponse:
        path = self._path(recording_id)
        if not path.is_file():
            raise InsightsReviewNotFoundError("No reviewed session insights were found")

        try:
            review = SessionInsightsReviewResponse.model_validate_json(
                path.read_text(encoding="utf-8")
            )
        except Exception as error:
            raise InsightsReviewStorageError("Failed to load reviewed session insights") from error

        if review.recording_id != recording_id:
            raise InsightsReviewStorageError("Reviewed insights do not match their filename")
        self._ensure_current(review.draft_id, review.source_version, draft)
        self._validate_stored_review(review, draft)
        return review

    def save(
        self,
        recording_id: UUID,
        request: SessionInsightsReviewRequest,
    ) -> SessionInsightsReviewResponse:
        draft = self._load_draft(recording_id)
        self._ensure_current(request.draft_id, request.source_version, draft)
        sections = self._review_sections(draft, request.items)

        with self._write_lock:
            self._ensure_current(
                request.draft_id, request.source_version, self._load_draft(recording_id)
            )
            current = self.current_summary(recording_id, draft)
            changed = sections != current.sections
            has_added_points = any(
                item.disposition == "added"
                for section in current.sections
                for item in section.items
            )
            if request.expected_revision is None and (
                request.operation is not None
                or has_added_points
                or (current.status == "draft" and current.revision > 1)
            ):
                raise InsightsReviewConflictError("Open the latest summary before saving")
            if (
                request.expected_revision is not None
                and request.expected_revision != current.revision
            ):
                if not changed and request.operation == "edit":
                    return current
                raise InsightsReviewConflictError(
                    "The summary changed. Open the latest revision before saving"
                )

            if request.operation == "edit" and not changed:
                return current
            if request.operation == "mark_reviewed" and changed:
                raise InsightsReviewConflictError(
                    "Save summary edits before marking the summary reviewed"
                )
            if not changed and current.status == "reviewed":
                return current

            reviewed = request.operation != "edit"
            result = SessionInsightsReviewResponse(
                recording_id=recording_id,
                draft_id=draft.draft_id,
                source_version=draft.source_version,
                status="reviewed" if reviewed else "draft",
                reviewed_at=datetime.now(UTC) if reviewed else None,
                sections=sections,
                revision=current.revision + int(changed),
            )
            self._save(result)
            return result

    def current_summary(
        self, recording_id: UUID, draft: CompletedSessionInsights | None = None
    ) -> SessionInsightsReviewResponse:
        draft = draft or self._load_draft(recording_id)
        try:
            return self._load_saved(recording_id, draft)
        except (InsightsReviewNotFoundError, InsightsReviewConflictError):
            original_items = [
                InsightReviewItemRequest(
                    item_id=bullet.item_id, disposition="retained", displayed_text=bullet.text
                )
                for section in draft.response().result.sections
                for bullet in section.bullets
            ]
            return SessionInsightsReviewResponse(
                recording_id=recording_id,
                draft_id=draft.draft_id,
                source_version=draft.source_version,
                status="draft",
                reviewed_at=None,
                revision=1,
                sections=self._review_sections(draft, original_items),
            )

    def summary_for_export(
        self, recording_id: UUID, draft_id: str, revision: int
    ) -> tuple[SessionInsightsReviewResponse, CompletedSessionInsights]:
        draft = self._load_draft(recording_id)
        summary = self.current_summary(recording_id, draft)
        if summary.draft_id != draft_id or summary.revision != revision:
            raise InsightsReviewConflictError("The summary changed. Download the latest revision.")
        return summary, draft

    @staticmethod
    def _review_sections(
        draft: CompletedSessionInsights, items: list[InsightReviewItemRequest]
    ) -> list[ReviewedInsightSection]:
        draft_response = draft.response()
        if draft_response.result.status != "draft":
            raise InsightsReviewValidationError(
                "There are no generated insights to review", reason="insufficient_source"
            )

        if len({item.item_id for item in items}) != len(items):
            raise InsightsReviewValidationError(
                "Review item IDs are duplicated", reason="duplicate_review_items"
            )
        generated = {item.item_id: item for item in items if item.disposition != "added"}
        expected_ids = {
            bullet.item_id
            for section in draft_response.result.sections
            for bullet in section.bullets
        }
        if set(generated) != expected_ids:
            raise InsightsReviewValidationError(
                "Review items do not match the generated draft", reason="invalid_review_items"
            )

        additions: dict[InsightSectionKey, list[ReviewedInsightItem]] = {
            section.key: [] for section in draft_response.result.sections
        }
        for item in items:
            if item.disposition != "added":
                if item.section_key is not None:
                    raise InsightsReviewValidationError(
                        "Generated items belong to their original section",
                        reason="moved_review_item",
                    )
                continue
            text = (item.displayed_text or "").strip()
            if (
                item.section_key is None
                or item.section_key not in additions
                or not text
                or not re.fullmatch(r"user-[a-z0-9-]{1,60}", item.item_id)
            ):
                raise InsightsReviewValidationError(
                    "A new point needs text and an existing summary section",
                    reason="invalid_added_item",
                )
            additions[item.section_key].append(
                ReviewedInsightItem(
                    item_id=item.item_id,
                    disposition="added",
                    original_text=None,
                    displayed_text=text,
                    provenance="client_edited",
                )
            )

        sections = []
        for section in draft_response.result.sections:
            reviewed_items = []
            for bullet in section.bullets:
                item = generated[bullet.item_id]
                text = item.displayed_text
                provenance = "source_backed"
                if item.disposition == "retained" and text != bullet.text:
                    raise InsightsReviewValidationError(
                        "Retained review text must match the generated draft",
                        reason="changed_retained_item",
                    )
                if item.disposition == "edited":
                    text = (text or "").strip()
                    if not text or text == bullet.text:
                        raise InsightsReviewValidationError(
                            "Edited review text must be non-empty and differ from the draft",
                            reason="invalid_edited_item",
                        )
                    provenance = "client_edited"
                if item.disposition == "removed" and text is not None:
                    raise InsightsReviewValidationError(
                        "Removed review text must be null", reason="text_on_removed_item"
                    )
                reviewed_items.append(
                    ReviewedInsightItem(
                        item_id=bullet.item_id,
                        disposition=item.disposition,
                        original_text=bullet.text,
                        displayed_text=text,
                        provenance=provenance,
                    )
                )
            sections.append(
                ReviewedInsightSection(
                    key=section.key,
                    heading=section.heading,
                    items=reviewed_items + additions[section.key],
                )
            )
        return sections

    def _load_draft(self, recording_id: UUID) -> CompletedSessionInsights:
        draft = self.insights_service.load_completed(recording_id)
        if draft is None:
            raise InsightsReviewDraftNotFoundError(
                "Generate session insights before reviewing them"
            )
        return draft

    @staticmethod
    def _ensure_current(
        draft_id: str,
        source_version: str,
        draft: CompletedSessionInsights,
    ) -> None:
        if draft_id != draft.draft_id or source_version != draft.source_version:
            raise InsightsReviewConflictError(
                "Session insights changed; review the latest draft before saving"
            )

    @staticmethod
    def _validate_stored_review(
        review: SessionInsightsReviewResponse,
        draft: CompletedSessionInsights,
    ) -> None:
        if (review.reviewed_at is None) != (review.status == "draft"):
            raise InsightsReviewStorageError("Saved summary status is invalid")
        try:
            expected = SessionInsightsReviewService._review_sections(
                draft,
                [
                    InsightReviewItemRequest(
                        item_id=item.item_id,
                        disposition=item.disposition,
                        displayed_text=item.displayed_text,
                        section_key=section.key if item.disposition == "added" else None,
                    )
                    for section in review.sections
                    for item in section.items
                ],
            )
        except (ValueError, InsightsReviewValidationError) as error:
            raise InsightsReviewStorageError("Saved summary items are invalid") from error
        if review.sections != expected:
            raise InsightsReviewStorageError("Saved summary items are invalid")

    def _path(self, recording_id: UUID) -> Path:
        return self.directory / f"{recording_id}{SUFFIX}"

    def _save(self, review: SessionInsightsReviewResponse) -> None:
        destination = self._path(review.recording_id)
        temporary = self.directory / f".{review.recording_id}.insights-review.tmp"
        try:
            with temporary.open("x", encoding="utf-8") as output:
                json.dump(review.model_dump(mode="json"), output, ensure_ascii=False, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
            temporary.replace(destination)
        except Exception as error:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            raise InsightsReviewStorageError("Failed to save reviewed session insights") from error
