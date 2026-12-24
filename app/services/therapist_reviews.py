import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from hashlib import sha256
from secrets import token_urlsafe
from time import time
from typing import Literal
from uuid import UUID, uuid4

from starlette.datastructures import State

from app.schemas.session_insights import StrictModel
from app.services.therapist_snapshot import (
    BoundSnapshot,
    FictionalSessionRequired,
    ReviewSnapshot,
    ShareBlocked,
    load_snapshot,
    require_fictional_session,
)
from app.services.workspaces import WorkspaceRegistry

type Decision = Literal["approved", "rejected"]

LINK_SECONDS = 24 * 60 * 60


class ReviewUnavailable(Exception):
    pass


class ReviewConflict(Exception):
    pass


class PatientReview(StrictModel):
    status: Literal["ready", "pending", "approved", "rejected", "expired", "revoked", "changed"]
    blocker: Literal["summary", "actions", "private_text"] | None = None
    version: str | None = None
    draft_id: str | None = None
    summary_revision: int | None = None
    link_id: str | None = None
    link_active: bool = False
    expires_at: int | None = None


class ReviewerReview(StrictModel):
    status: Literal["pending", "approved", "rejected"]
    snapshot: ReviewSnapshot


class TherapistReviews:
    def __init__(self, registry: WorkspaceRegistry):
        self.registry = registry
        with self._transaction() as connection:
            connection.execute(
                """CREATE TABLE IF NOT EXISTS therapist_reviews (
                    workspace_id TEXT NOT NULL REFERENCES sessions(workspace_id) ON DELETE CASCADE,
                    recording_id TEXT NOT NULL,
                    link_id TEXT NOT NULL,
                    token_hash TEXT UNIQUE,
                    expires_at INTEGER NOT NULL,
                    version TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    decision TEXT CHECK (decision IN ('approved', 'rejected')),
                    PRIMARY KEY (workspace_id, recording_id)
                )"""
            )

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # Serialize decisions, replacements and workspace reset, including when a tab retries.
        with self.registry.lock, closing(sqlite3.connect(self.registry.database)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("BEGIN IMMEDIATE")
            with connection:
                yield connection

    def patient_status(
        self, services: State, workspace_id: str, recording_id: UUID
    ) -> PatientReview:
        with self._transaction() as connection, services.therapist_review_content_lock:
            row = self._patient_row(connection, workspace_id, recording_id)
            return self._status(services, recording_id, row)

    def create(
        self,
        services: State,
        workspace_id: str,
        recording_id: UUID,
        version: str,
        link_id: str | None,
    ) -> tuple[PatientReview, str]:
        with self._transaction() as connection, services.therapist_review_content_lock:
            row = self._patient_row(connection, workspace_id, recording_id)
            current = load_snapshot(services, recording_id)
            if version != current.version or link_id != (row["link_id"] if row else None):
                raise ReviewConflict
            expiry = connection.execute(
                "SELECT expires_at FROM sessions WHERE workspace_id = ?", (workspace_id,)
            ).fetchone()
            now = int(time())
            expires_at = min(expiry["expires_at"], now + LINK_SECONDS)
            if expires_at <= now:
                raise ReviewUnavailable
            token = token_urlsafe(32)
            new_link_id = str(uuid4())
            decision = row["decision"] if row and row["version"] == current.version else None
            connection.execute(
                """INSERT INTO therapist_reviews VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (workspace_id, recording_id) DO UPDATE SET
                     link_id = excluded.link_id, token_hash = excluded.token_hash,
                     expires_at = excluded.expires_at, version = excluded.version,
                     snapshot = excluded.snapshot, decision = excluded.decision""",
                (
                    workspace_id,
                    str(recording_id),
                    new_link_id,
                    _token_hash(token),
                    expires_at,
                    version,
                    current.content.model_dump_json(),
                    decision,
                ),
            )
            status = self._status(
                services,
                recording_id,
                self._patient_row(connection, workspace_id, recording_id),
                current=current,
            )
            connection.commit()
            return status, token

    def revoke(
        self, services: State, workspace_id: str, recording_id: UUID, link_id: str
    ) -> PatientReview:
        with self._transaction() as connection, services.therapist_review_content_lock:
            row = self._patient_row(connection, workspace_id, recording_id)
            require_fictional_session(services, recording_id)
            if row is None or row["link_id"] != link_id:
                raise ReviewConflict
            result = self._status(services, recording_id, row)
            connection.execute(
                "UPDATE therapist_reviews SET token_hash = NULL, snapshot = '' "
                "WHERE workspace_id = ? AND recording_id = ?",
                (workspace_id, str(recording_id)),
            )
            result.link_active = False
            if result.status in {"pending", "expired"}:
                result.status = "revoked"
            connection.commit()
            return result

    def reviewer(self, token: str, decision: Decision | None = None) -> ReviewerReview:
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            raise ReviewUnavailable
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT review.* FROM therapist_reviews AS review
                   JOIN sessions USING (workspace_id)
                   WHERE review.token_hash = ? AND review.expires_at > ?
                   AND sessions.expires_at > ?""",
                (_token_hash(token), int(time()), int(time())),
            ).fetchone()
            if row is None:
                raise ReviewUnavailable
            with self.registry.use_active(row["workspace_id"]) as services:
                if services is None:
                    raise ReviewUnavailable
                with services.therapist_review_content_lock:
                    return self._review_current(connection, services, row, decision)

    def _review_current(
        self,
        connection: sqlite3.Connection,
        services: State,
        row: sqlite3.Row,
        decision: Decision | None,
    ) -> ReviewerReview:
        try:
            current = load_snapshot(services, UUID(row["recording_id"]))
        except (FictionalSessionRequired, ShareBlocked) as error:
            raise ReviewUnavailable from error
        if current.version != row["version"] or row["expires_at"] <= int(time()):
            raise ReviewUnavailable
        saved = row["decision"]
        if saved and decision and saved != decision:
            raise ReviewConflict
        if decision and not saved:
            connection.execute(
                "UPDATE therapist_reviews SET decision = ? WHERE link_id = ?",
                (decision, row["link_id"]),
            )
            # Commit before releasing the content lock so an edit or a decision wins in order.
            connection.commit()
        return ReviewerReview(
            status=saved or decision or "pending",
            snapshot=ReviewSnapshot.model_validate_json(row["snapshot"]),
        )

    @staticmethod
    def _patient_row(connection: sqlite3.Connection, workspace_id: str, recording_id: UUID):
        active = connection.execute(
            "SELECT 1 FROM sessions WHERE workspace_id = ? AND expires_at > ?",
            (workspace_id, int(time())),
        ).fetchone()
        if active is None:
            raise ReviewUnavailable
        return connection.execute(
            "SELECT * FROM therapist_reviews WHERE workspace_id = ? AND recording_id = ?",
            (workspace_id, str(recording_id)),
        ).fetchone()

    @staticmethod
    def _status(
        services: State,
        recording_id: UUID,
        row: sqlite3.Row | None,
        *,
        current: BoundSnapshot | None = None,
    ) -> PatientReview:
        try:
            current = current or load_snapshot(services, recording_id)
        except ShareBlocked as error:
            return PatientReview(
                status="changed" if row else "ready",
                blocker=error.reason,
                link_id=row["link_id"] if row else None,
            )
        result = PatientReview(
            status="ready",
            version=current.version,
            draft_id=current.draft_id,
            summary_revision=current.summary_revision,
        )
        if row is None:
            return result
        result.link_id = row["link_id"]
        if row["version"] != current.version:
            result.status = "changed"
            return result
        result.expires_at = row["expires_at"]
        result.link_active = bool(row["token_hash"] and row["expires_at"] > int(time()))
        result.status = row["decision"] or (
            "pending" if result.link_active else "expired" if row["token_hash"] else "revoked"
        )
        return result


def _token_hash(token: str) -> str:
    return sha256(token.encode()).hexdigest()
